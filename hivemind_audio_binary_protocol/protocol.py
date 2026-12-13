import heapq
import itertools
import os
import queue
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from queue import Queue
from typing import Dict, Any, Iterator, List, Set, Tuple, Optional, Union

import pybase64
from hivemind_bus_client.message import HiveMessage, HiveMessageType, HiveMindBinaryPayloadType
from hivemind_core.protocol import HiveMindClientConnection
from hivemind_plugin_manager.protocols import BinaryDataHandlerProtocol, ClientCallbacks
from ovos_bus_client import MessageBusClient
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session
from ovos_bus_client.util import get_message_lang
from ovos_plugin_manager.stt import OVOSSTTFactory
from ovos_plugin_manager.templates.microphone import Microphone
from ovos_plugin_manager.templates.stt import STT
from ovos_plugin_manager.templates.transformers import AudioLanguageDetector
from ovos_plugin_manager.templates.tts import TTS
from ovos_plugin_manager.templates.vad import VADEngine
from ovos_plugin_manager.tts import OVOSTTSFactory
from ovos_plugin_manager.utils.audio import AudioData
from ovos_plugin_manager.utils.tts_cache import hash_sentence
from ovos_plugin_manager.vad import OVOSVADFactory
from ovos_plugin_manager.wakewords import OVOSWakeWordFactory
from ovos_simple_listener import SimpleListener, ListenerCallbacks
from ovos_utils.fakebus import FakeBus
from ovos_utils.log import LOG

from hivemind_audio_binary_protocol.transformers import (AudioTransformersService,
                                                         DialogTransformersService,
                                                         MetadataTransformersService,
                                                         TTSTransformersService,
                                                         UtteranceTransformersService)


# The only audio format this node can process: the HIVEMIND-AUDIO-1 §2
# default, signed 16-bit PCM at 16 kHz. There is no resampling step here, so
# a payload that states anything else is rejected rather than misread (§2).
SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2


def _is_supported_audio_format(sample_rate: int, sample_width: int) -> bool:
    return sample_rate == SAMPLE_RATE and sample_width == SAMPLE_WIDTH


def _unlink_quietly(path: str) -> None:
    """Delete ``path``, ignoring a file that is already gone."""
    try:
        os.unlink(path)
    except OSError:
        pass


# A client that may ask for ``speak:synth`` gets every ``speak`` addressed to it
# synthesised ahead (``tts_prefetch``), so its ``speak:synth`` for the same
# sentence is answered from the TTS cache, or joins the synthesis already
# running, instead of starting a new one after a network round trip.
#: A reply sentence, under both spellings: ovos-core emits ``ovos.utterance.speak``
#: and, while its legacy bus names are on, ``speak`` as well (one synthesis).
PREFETCH_MSG_TYPES = ("speak", "ovos.utterance.speak")
SYNTH_MSG_TYPE = "speak:synth"
#: Default number of threads that synthesise ahead.
PREFETCH_WORKERS = 2
#: Default number of syntheses this hub runs at once (``tts_synth_concurrency``).
#: The TTS engine (phoonnx) uses every core it has, so a second synthesis at
#: the same time only slows the first: the reply's first sentence is never
#: shared with a later one. Syntheses wait in the order their sentences came.
SYNTH_CONCURRENCY = 1
#: How long a synthesis whose turn has come waits for an earlier sentence
#: whose place is taken but which has not reached ``SynthGate`` yet: two
#: prefetch threads start together, and the later sentence's thread can get
#: there first (seconds).
SYNTH_ORDER_GRACE = 0.2
#: At most this many prefetches wait for a thread; more are not started.
PREFETCH_MAX_PENDING = 32
#: How long a ``speak:synth`` waits for a synthesis already running for the
#: same sentence before it gives up and synthesises on its own (seconds).
SYNTH_JOIN_TIMEOUT = 30.0
#: How long a finished synthesis stays joinable by key, which matters when the
#: TTS plugin's own cache is off (seconds), and how many such results are kept.
SYNTH_RESULT_TTL = 60.0
SYNTH_RESULT_MAX = 256
#: Threads that answer ``speak:synth`` requests. The agent bus calls its
#: handlers one at a time on the thread that also forwards every bus message
#: to the clients, so the synthesis must not run there.
SYNTH_ANSWER_WORKERS = 4
#: When this many answers are already queued, the next request is answered on
#: the bus thread, as it was before answers had threads of their own.
SYNTH_ANSWER_MAX_PENDING = 64


@dataclass
class SharedSynth:
    """One synthesis of one sentence in one voice, shared by everyone who asks.

    The first caller for a key owns it and runs the TTS plugin; every other
    caller for the same key waits on ``done`` and takes the same file.
    """
    done: threading.Event = field(default_factory=threading.Event)
    wav: Optional[str] = None
    error: Optional[BaseException] = None
    finished_at: float = 0.0
    prefetched: bool = False


class SynthGate:
    """At most ``slots`` syntheses at once, the earliest sentence first.

    ``reserve()`` gives each synthesis its place when its sentence is seen
    (a ``speak`` forwarded, a ``speak:synth`` received), on the agent bus
    thread, so places follow the order the sentences were said. The threads
    that synthesise start later and can reach ``turn()`` in another order:
    the second sentence's thread may arrive first. So a free slot goes to the
    lowest place waiting, and only once every lower place still on its way
    has arrived, been ``release()``d, or had ``grace`` seconds to arrive.
    """

    def __init__(self, slots: int, grace: float = SYNTH_ORDER_GRACE) -> None:
        """
        Args:
            slots: Syntheses allowed at once (at least 1).
            grace: Seconds a synthesis whose turn has come waits for an
                earlier place still on its way.
        """
        self._cond = threading.Condition()
        self._slots = max(1, slots)
        self._grace = max(0.0, grace)
        self._busy = 0
        self._waiting: List[int] = []
        self._running: Set[int] = set()
        self._open: Set[int] = set()
        self._places = itertools.count()

    def reserve(self) -> int:
        """Take the next place. Its holder calls ``turn()`` to synthesise, or
        ``release()`` when it will not.

        Returns:
            int: The place; lower goes first.
        """
        with self._cond:
            order = next(self._places)
            self._open.add(order)
            return order

    def release(self, order: Optional[int]) -> None:
        """Say that ``order`` will not come to ``turn()`` (any more), so the
        places after it do not wait for it. Safe to call more than once.

        Args:
            order: A place from ``reserve()``, or ``None``.
        """
        if order is None:
            return
        with self._cond:
            if order in self._open:
                self._open.discard(order)
                self._cond.notify_all()

    def _on_its_way(self, order: int) -> List[int]:
        """Lower places reserved but neither running nor released."""
        return [o for o in self._open if o < order and o not in self._running]

    @contextmanager
    def turn(self, order: int) -> Iterator[None]:
        """Hold a slot for one synthesis, once every earlier place has had
        its turn or given it up.

        Args:
            order: The synthesis's place; lower goes first.
        """
        with self._cond:
            heapq.heappush(self._waiting, order)
            deadline: Optional[float] = None
            while True:
                if self._busy < self._slots and self._waiting[0] == order:
                    late = self._on_its_way(order)
                    if not late:
                        break
                    now = time.monotonic()
                    if deadline is None:
                        deadline = now + self._grace
                    if now >= deadline:
                        # they missed their place; they still go by order
                        # when they come, but nobody waits for them again
                        self._open.difference_update(late)
                        break
                    self._cond.wait(deadline - now)
                else:
                    self._cond.wait()
            heapq.heappop(self._waiting)
            self._busy += 1
            self._running.add(order)
            self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                self._busy -= 1
                self._running.discard(order)
                self._open.discard(order)
                self._cond.notify_all()


@dataclass
class SynthTurns:
    """One client's ``speak:synth`` answers not sent yet, in the order asked.

    ``pending`` holds the tickets in arrival order. An answer that is ready
    before the ones ahead of it is parked in ``ready`` (``None`` for a failed
    one), and the thread that finished it goes back to work; whoever
    completes the head of ``pending`` sends every answer it unblocks
    (``flushing`` marks that one thread). ``deadlines`` says how long the
    head may hold the answers behind it.
    """
    pending: List[int] = field(default_factory=list)
    ready: Dict[int, Optional[HiveMessage]] = field(default_factory=dict)
    deadlines: Dict[int, float] = field(default_factory=dict)
    flushing: bool = False
    timer_for: Optional[int] = None


class AudioCallbacks(ListenerCallbacks):
    """
    Callbacks for handling various stages of audio recognition
    """

    def __init__(self, bus: Optional[Union[MessageBusClient, FakeBus]] = None) -> None:
        """
        Initialize AudioCallbacks with an optional message bus.
        
        Parameters:
            bus: Message bus client used to emit and receive messages. If omitted, a FakeBus bound to a new Session is created for testing or isolated use.
        """
        self.bus = bus or FakeBus(session=Session())

    def listen_callback(cls):
        """
        Signal the start of a listening session and emit bus events to begin recording.
        
        Emits a "mycroft.audio.play_sound" message to play the start-listening sound, a "recognizer_loop:wakeword" event, and a "recognizer_loop:record_begin" event; also logs the state transition to IN_COMMAND.
        """
        LOG.info("New loop state: IN_COMMAND")
        cls.bus.emit(Message("mycroft.audio.play_sound",
                             {"uri": "snd/start_listening.wav"}))
        cls.bus.emit(Message("recognizer_loop:wakeword"))
        cls.bus.emit(Message("recognizer_loop:record_begin"))

    def end_listen_callback(cls):
        """
        Signal that listening has ended and notify the message bus.
        
        Emits a "recognizer_loop:record_end" event on the instance bus and logs the transition to the WAITING_WAKEWORD state.
        """
        LOG.info("New loop state: WAITING_WAKEWORD")
        cls.bus.emit(Message("recognizer_loop:record_end"))

    def error_callback(cls, audio: AudioData):
        """
        Handle an STT error by emitting a speech recognition "unknown" event on the bus.
        
        Parameters:
            audio (AudioData): The audio that failed transcription; provided for context but not returned.
        """
        LOG.error("STT Failure")
        cls.bus.emit(Message("recognizer_loop:speech.recognition.unknown"))

    def text_callback(cls, utterance: str, lang: str):
        """
        Callback triggered when text is successfully transcribed.

        Args:
            utterance: The transcribed text.
            lang: The language of the transcription.
        """
        LOG.info(f"STT: {utterance}")
        cls.bus.emit(Message("recognizer_loop:utterance",
                             {"utterances": [utterance], "lang": lang}))


@dataclass
class FakeMicrophone(Microphone):
    """
    A async implementation of a Microphone from a client connection.
    """
    # Bounded to ~a few seconds of audio at the default 4096-byte chunk size
    # (256ms/chunk @ 16kHz mono 16-bit -> 200 chunks ~= 51s worst case, well
    # above the STT/VAD drain cadence). An unbounded queue lets a client that
    # streams faster than it is drained grow the process memory without limit.
    queue: "Queue[Optional[bytes]]" = field(default_factory=lambda: Queue(maxsize=200))
    _is_running: bool = False
    sample_rate: int = SAMPLE_RATE
    sample_width: int = SAMPLE_WIDTH
    sample_channels: int = 1
    chunk_size: int = 4096

    def start(self) -> None:
        """
        Start the microphone
        """
        self._is_running = True

    def put_chunk(self, chunk: bytes) -> None:
        """
        Enqueue a chunk of audio data, dropping the oldest queued chunk if full.

        A live mic feed must never block or grow unbounded when the producer
        (network receive) outpaces the consumer (STT/VAD read_chunk): recent
        audio is what matters, so on overflow the oldest chunk is discarded to
        make room for the new one.
        """
        while True:
            try:
                self.queue.put_nowait(chunk)
                return
            except queue.Full:
                try:
                    self.queue.get_nowait()
                except queue.Empty:
                    pass

    def read_chunk(self) -> Optional[bytes]:
        """
        Read a chunk of audio data from the queue.

        Returns:
            A chunk of audio data or None if the queue is empty.
        """
        try:
            return self.queue.get(timeout=0.5)
        except queue.Empty:
            return None
        except Exception as e:
            LOG.exception(e)
            return None

    def stop(self) -> None:
        """
        Stop the microphone
        """
        self._is_running = False
        while not self.queue.empty():
            self.queue.get()
        self.queue.put_nowait(None)


@dataclass
class PluginOptions:
    """
    Configuration for plugins used in the listener.
    """
    wakeword: str = "hey_mycroft"
    tts: TTS = field(default_factory=OVOSTTSFactory.create)
    stt: STT = field(default_factory=OVOSSTTFactory.create)
    vad: VADEngine = field(default_factory=OVOSVADFactory.create)
    lang_detector: Optional[AudioLanguageDetector] = None  # legacy; AudioLanguageDetector plugins now run in the audio_transformers chain
    utterance_transformers: List[str] = field(default_factory=list)
    metadata_transformers: List[str] = field(default_factory=list)
    dialog_transformers: List[str] = field(default_factory=list)
    audio_transformers: List[str] = field(default_factory=list)
    tts_transformers: List[str] = field(default_factory=list)


@dataclass
class AudioBinaryProtocol(BinaryDataHandlerProtocol):
    """wrapper for encapsulating logic for handling incoming binary data"""
    plugins: Optional[PluginOptions] = None
    utterance_transformers: Optional[UtteranceTransformersService] = None
    metadata_transformers: Optional[MetadataTransformersService] = None
    dialog_transformers: Optional[DialogTransformersService] = None
    audio_transformers: Optional[AudioTransformersService] = None
    tts_transformers: Optional[TTSTransformersService] = None
    config: Dict[str, Any] = field(default_factory=dict)
    hm_protocol: Optional['AudioReceiverProtocol'] = None
    callbacks: Optional[ClientCallbacks] = None
    listeners = {}
    # peers currently streaming RAW_AUDIO in a format we can not process; they
    # are told once, not once per chunk (AUDIO-1 §2 — a raw stream is
    # continuous, so a per-chunk refusal would flood the peer)
    refused_streams = set()

    def __post_init__(self):
        # Configure wakeword, TTS, STT, and VAD plugins
        if self.plugins is None:

            if not self.config:
                LOG.warning("No config passed to AudioBinaryProtocol, "
                            "reading mycroft.conf to select plugins")
                # use regular mycroft.conf
                from ovos_config import Configuration
                config = Configuration()
                self.config["stt"] = config["stt"]
                self.config["tts"] = config["tts"]
                self.config["vad"] = config["listener"]["VAD"]
                self.config["wakeword"] = config["listener"]["wake_word"]
                self.config["hotwords"] = config["hotwords"]
                self.config["utterance_transformers"] = list(config.get("utterance_transformers", {}))
                self.config["dialog_transformers"] = list(config.get("dialog_transformers", {}))
                self.config["metadata_transformers"] = list(config.get("metadata_transformers", {}))
                self.config["audio_transformers"] = list(config.get("audio_transformers", {}))
                self.config["tts_transformers"] = list(config.get("tts_transformers", {}))

            LOG.debug(f"Loading STT '{self.config['stt']['module']}': {self.config['stt']}")
            stt = OVOSSTTFactory.create(self.config["stt"])
            LOG.debug(f"Loading TTS '{self.config['tts']['module']}': {self.config['tts']}")
            tts = OVOSTTSFactory.create(self.config["tts"])
            LOG.debug(f"Loading VAD '{self.config['vad']['module']}': {self.config['vad']}")
            vad = OVOSVADFactory.create(self.config["vad"])
            ww = self.config.get("wakeword") or self.config.get("wake_word") # backwards compat

            # a deployer config block that sets stt/tts/vad but omits hotwords
            # (or a wake_word) is a *partial* block and skips the whole-block
            # mycroft.conf fallback above; resolve those two the same way here
            # so a misconfigured hub fails at construction, not on the first
            # RAW_AUDIO frame a satellite streams
            from ovos_config import Configuration
            if "hotwords" not in self.config:
                self.config["hotwords"] = Configuration()["hotwords"]
            if not ww:
                ww = Configuration()["listener"]["wake_word"]
            if ww not in self.config["hotwords"]:
                raise ValueError(f"selected wake word '{ww}' has no entry in "
                                  f"the 'hotwords' config, satellites streaming "
                                  f"audio would crash this hub")

            self.plugins = PluginOptions(
                wakeword=ww,  # TODO - allow per client
                stt=stt,
                tts=tts,
                vad=vad,
                dialog_transformers=self.config.get("dialog_transformers", []),
                utterance_transformers=self.config.get("utterance_transformers", []),
                metadata_transformers=self.config.get("metadata_transformers", []),
                audio_transformers=self.config.get("audio_transformers", []),
                tts_transformers=self.config.get("tts_transformers", [])
            )

        if self.utterance_transformers is None:
            self.utterance_transformers = UtteranceTransformersService(
                self.agent_protocol.bus, self.plugins.utterance_transformers)
        if self.dialog_transformers is None:
            self.dialog_transformers = DialogTransformersService(
                self.agent_protocol.bus, self.plugins.dialog_transformers)
        if self.metadata_transformers is None:
            self.metadata_transformers = MetadataTransformersService(
                self.agent_protocol.bus, self.plugins.metadata_transformers)
        if self.audio_transformers is None:
            self.audio_transformers = AudioTransformersService(
                self.agent_protocol.bus, self.plugins.audio_transformers)
        if self.tts_transformers is None:
            self.tts_transformers = TTSTransformersService(
                self.agent_protocol.bus, self.plugins.tts_transformers)

        # ensure client audio listener is closed when client disconnects
        if not self.callbacks:
            self.callbacks = ClientCallbacks(on_disconnect=AudioBinaryProtocol.stop_listener)
        else:
            original = self.callbacks.on_disconnect

            def wrapper(c):
                try:
                    original(c)
                except:
                    raise
                finally:
                    AudioBinaryProtocol.stop_listener(c)

            self.callbacks.on_disconnect = wrapper

        # agent protocol payloads with binary audio results
        self.agent_protocol.bus.on("recognizer_loop:b64_audio", self.handle_audio_b64)
        self.agent_protocol.bus.on("recognizer_loop:b64_transcribe", self.handle_transcribe_b64)
        self.agent_protocol.bus.on("speak:b64_audio", self.handle_speak_b64)
        self.agent_protocol.bus.on(SYNTH_MSG_TYPE, self.handle_speak_synth)
        # synthesise a reply's sentences ahead for the clients that will ask
        # for them (speak:synth), as soon as the hub forwards them
        self._ensure_synth_state()
        if self.config.get("tts_prefetch", True):
            for msg_type in PREFETCH_MSG_TYPES:
                self.agent_protocol.bus.on(msg_type, self.handle_speak_prefetch)

    def add_listener(self, client: HiveMindClientConnection) -> None:
        """
        Register and start a per-client audio listener and message forwarder.
        
        Sets up a FakeBus bound to the client's session, attaches a message handler that forwards listener events to the client and injects
        "recognizer_loop:utterance" messages into the agent protocol, creates a SimpleListener using the configured plugins (mic, VAD,
        wakeword, STT, callbacks), stores the listener in AudioBinaryProtocol.listeners under the client's peer, and starts it.
        
        Parameters:
            client (HiveMindClientConnection): The HiveMind client connection to attach the listener to.
        """
        LOG.info(f"Creating listener for peer: {client.peer}")
        bus = FakeBus(session=client.sess)
        bus.connected_event = threading.Event()  # TODO missing in FakeBus
        bus.connected_event.set()

        def on_msg(m: str):
            m: Message = Message.deserialize(m)
            hm: HiveMessage = HiveMessage(HiveMessageType.BUS, payload=m)
            client.send(hm)  # forward listener messages to the client
            if m.msg_type == "recognizer_loop:utterance":
                self.hm_protocol.handle_message(hm, client)  # process it as if it came from the client

        bus.on("message", on_msg)

        # TODO allow different per client
        ww_cfg = self.config["hotwords"][self.plugins.wakeword]
        LOG.debug(f"Loading client Wake Word '{self.plugins.wakeword}': {ww_cfg}")

        AudioBinaryProtocol.listeners[client.peer] = SimpleListener(
            mic=FakeMicrophone(),
            vad=self.plugins.vad,
            wakeword=OVOSWakeWordFactory.create_hotword(self.plugins.wakeword, self.config["hotwords"]),
            stt=self.plugins.stt,
            callbacks=AudioCallbacks(bus)
        )
        AudioBinaryProtocol.listeners[client.peer].start()

    @classmethod
    def stop_listener(cls, client: HiveMindClientConnection) -> None:
        """
        Stop and remove a listener for a disconnected client.

        Args:
            client: The HiveMind client connection.
        """
        cls.refused_streams.discard(client.peer)
        if client.peer in cls.listeners:
            LOG.info(f"Stopping listener for key: {client.peer}")
            cls.listeners[client.peer].stop()
            cls.listeners.pop(client.peer)

    # helpers
    def transform_utterances(self, utterances: List[str], lang: str) -> Tuple[str, Dict]:
        """
        Pipe utterance through transformer plugins to get more metadata.
        Utterances may be modified by any parser and context overwritten
        """
        original = list(utterances)
        context = {}
        if utterances:
            utterances, context = self.utterance_transformers.transform(utterances, dict(lang=lang))
            if original != utterances:
                LOG.debug(f"utterances transformed: {original} -> {utterances}")
        return utterances, context

    def transform_dialogs(self, utterance: str, lang: str) -> Tuple[str, Dict]:
        """
        Pipe utterance through transformer plugins to get more metadata.
        Utterances may be modified by any parser and context overwritten
        """
        original = utterance
        context = {}
        if utterance:
            utterance, context = self.dialog_transformers.transform(utterance, dict(lang=lang))
            if original != utterance:
                LOG.debug(f"speak transformed: {original} -> {utterance}")
        return utterance, context

    def transform_audio(self, audio: AudioData) -> Tuple[AudioData, Dict]:
        """
        Pipe audio through the audio transformer chain before the STT stage.
        The returned context may carry e.g. stt_lang from an
        AudioLanguageDetector plugin in the chain.
        """
        if not self.audio_transformers.plugins:
            return audio, {}
        chunk, context = self.audio_transformers.transform(audio.frame_data)
        return AudioData(chunk, audio.sample_rate, audio.sample_width), context

    def transform_tts_audio(self, wav: str) -> str:
        """
        Pipe a synthesized file through the tts transformer chain, operating
        on a temp copy so the TTS plugin's audio cache is never mutated.
        """
        if not self.tts_transformers.plugins:
            return wav
        ext = os.path.splitext(wav)[1] or ".wav"
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as f:
            tmp_path = f.name
        shutil.copy(wav, tmp_path)
        transformed, _ = self.tts_transformers.transform(tmp_path)
        return transformed

    def get_tts(self, message: Optional[Message] = None, order: Optional[int] = None) -> str:
        """
        Generate TTS audio for the given utterance.

        Args:
            message (Message, optional): A Mycroft Message object containing the 'utterance' key.
            order (int, optional): The request's place among syntheses
                (``_next_synth_order()``); taken now when not given.

        Returns:
            str: Path to the generated audio file. Usually the TTS plugin's
            cache file, as before. A request that stopped waiting for a
            synthesis still running gets a file made for it only
            (``_synth_private()``): that file is the caller's, and nothing
            here deletes it.
        """
        utterance = message.data['utterance']
        ctxt = self.plugins.tts._get_ctxt({"message": message})
        wav = str(self._synth_shared(utterance, ctxt, order=order))
        try:
            path = self.transform_tts_audio(wav)
        except BaseException:
            self._discard_private(wav)
            raise
        if path == wav:
            self._hand_over_private(wav)
        else:  # the caller gets the transformed copy: the private source is spent
            self._discard_private(wav)
        return path

    # one synthesis per sentence and voice, shared
    def _ensure_synth_state(self) -> None:
        """Create the shared-synthesis state once per instance.

        Kept out of the dataclass fields so the constructor signature, which
        hivemind-plugin-manager calls with keyword arguments, does not change.
        """
        if getattr(self, "_synths_lock", None) is not None:
            return
        self._synths_lock = threading.Lock()
        self._synths: Dict[Tuple[str, str], SharedSynth] = {}
        # per client: (TTS voice language, dialog transformer language) its
        # last speak:synth resolved to
        self._synth_langs: Dict[str, Tuple[str, Optional[str]]] = {}
        self._prefetch_pool: Optional[ThreadPoolExecutor] = None
        self._prefetch_pending = 0
        # per client, the order its speak:synth requests came in, so their
        # answers leave in that order (see _take_synth_turn)
        self._synth_turns_cond = threading.Condition()
        self._synth_turns: Dict[str, SynthTurns] = {}
        self._synth_tickets = itertools.count()
        # private synthesis files (_synth_private) still to delete, by the
        # path a reader gets, with every path made for it
        self._private_wavs: Dict[str, List[str]] = {}
        self._answer_pool: Optional[ThreadPoolExecutor] = None
        self._answers_pending = 0
        # syntheses run at most tts_synth_concurrency at once, earliest first
        self._synth_gate = SynthGate(int(self.config.get("tts_synth_concurrency", SYNTH_CONCURRENCY)))

    def _next_synth_order(self) -> int:
        """The next place among syntheses: the earlier a sentence was seen,
        the sooner it is synthesised (``SynthGate``). Whoever takes one
        either synthesises with it or gives it back
        (``SynthGate.release()``)."""
        self._ensure_synth_state()
        return self._synth_gate.reserve()

    def _synth_key(self, utterance: str, ctxt: Any) -> Tuple[str, str]:
        """The TTS cache's own identity of a sentence: voice (plugin, voice,
        language) and the sentence's hash."""
        return str(ctxt.tts_id), hash_sentence(utterance)

    def _forget_old_synths(self, now: float) -> None:
        """Drop finished results past their TTL, and the oldest beyond the cap.

        Called with ``_synths_lock`` held.
        """
        ttl = float(self.config.get("tts_result_ttl", SYNTH_RESULT_TTL))
        for key in [k for k, s in self._synths.items()
                    if s.done.is_set() and now - s.finished_at > ttl]:
            self._synths.pop(key, None)
        finished = [(s.finished_at, k) for k, s in self._synths.items() if s.done.is_set()]
        excess = len(finished) - SYNTH_RESULT_MAX
        if excess > 0:
            for _, key in sorted(finished)[:excess]:
                self._synths.pop(key, None)

    def _synth_shared(self, utterance: str, ctxt: Any, prefetch: bool = False,
                      order: Optional[int] = None) -> Optional[str]:
        """Synthesise ``utterance`` once, however many callers ask for it.

        The first caller for a (voice, sentence) key runs the TTS plugin; a
        caller that arrives while it runs waits for it and takes the same
        file, and one that arrives later takes the finished file for
        ``tts_result_ttl`` seconds (the plugin's own cache, when on, keeps it
        longer).

        A prefetch that finds the sentence already synthesised or running
        returns at once: nobody waits for its result, and waiting would hold a
        prefetch thread that the next sentence of the reply needs.

        A failed shared synthesis is not reused: the caller tries once more,
        as the new owner or by joining whoever took over. A shared synthesis
        still running after ``tts_join_timeout`` is left alone: the caller
        synthesises into a file of its own (``_synth_private()``), since the
        TTS cache path of the sentence is the one the owner is still writing.

        Args:
            utterance: The sentence to speak, after dialog transformers.
            ctxt: The TTS plugin's context for this request (voice, language).
            prefetch: True when nobody has asked for the audio yet.
            order: The caller's place among syntheses (``SynthGate``); a
                new one, after every earlier caller, when not given.

        Returns:
            Optional[str]: Path to the synthesised audio file. ``None`` only
            for a prefetch that found another synthesis of the sentence still
            running.
        """
        self._ensure_synth_state()
        if order is None:
            order = self._next_synth_order()
        try:
            return self._synth_shared_in_order(utterance, ctxt, prefetch, order)
        finally:
            self._synth_gate.release(order)

    def _synth_shared_in_order(self, utterance: str, ctxt: Any, prefetch: bool,
                               order: int) -> Optional[str]:
        """``_synth_shared()`` with the caller's place taken.

        Args:
            utterance: The sentence to speak, after dialog transformers.
            ctxt: The TTS plugin's context for this request (voice, language).
            prefetch: True when nobody has asked for the audio yet.
            order: The caller's place among syntheses (``SynthGate``).

        Returns:
            Optional[str]: As ``_synth_shared()``.
        """
        key = self._synth_key(utterance, ctxt)
        timeout = float(self.config.get("tts_join_timeout", SYNTH_JOIN_TIMEOUT))
        started = time.monotonic()
        for _attempt in range(2):
            with self._synths_lock:
                self._forget_old_synths(time.monotonic())
                shared = self._synths.get(key)
                reusable = shared is not None and (
                    not shared.done.is_set()
                    or (shared.error is None and shared.wav is not None
                        and os.path.isfile(shared.wav)))
                owner = not reusable
                if owner:
                    shared = SharedSynth(prefetched=prefetch)
                    self._synths[key] = shared

            if owner:
                return self._synth_owned(key, shared, utterance, ctxt, order)
            if prefetch:
                return shared.wav

            # waiting on another synthesis: the places after this one go on
            self._synth_gate.release(order)
            ran = "prefetched" if shared.prefetched else "running"
            remaining = max(0.0, timeout - (time.monotonic() - started))
            if shared.done.wait(remaining) and shared.error is None and shared.wav:
                LOG.debug(f"TTS shared ({ran}, waited {time.monotonic() - started:.3f}s): {key[1]}")
                return shared.wav
            if not shared.done.is_set():
                break  # still running: its cache file is not ours to write
            LOG.warning(f"TTS shared synthesis failed ({ran}), synthesising again: {key[1]}")

        LOG.warning(f"TTS shared synthesis unusable after {time.monotonic() - started:.3f}s, "
                    f"synthesising into a file of its own: {key[1]}")
        return self._synth_private(utterance, ctxt, order)

    def _synth_owned(self, key: Tuple[str, str], shared: SharedSynth,
                     utterance: str, ctxt: Any, order: int) -> str:
        """Run the TTS plugin for a shared synthesis this caller owns, and
        publish the outcome to everyone waiting on it.

        Args:
            key: The shared-synthesis key (voice, sentence hash).
            shared: The entry this caller created for ``key``.
            utterance: The sentence to speak.
            ctxt: The TTS plugin's context (voice, language).
            order: The caller's place among syntheses (``SynthGate``).

        Returns:
            str: Path to the synthesised audio file (the TTS cache's path).
        """
        try:
            with self._synth_gate.turn(order):
                wav, _ = self.plugins.tts.synth(utterance, ctxt)
            shared.wav = str(wav)
            return shared.wav
        except BaseException as e:
            shared.error = e
            with self._synths_lock:
                if self._synths.get(key) is shared:
                    self._synths.pop(key, None)
            raise
        finally:
            shared.finished_at = time.monotonic()
            shared.done.set()

    def _synth_private(self, utterance: str, ctxt: Any, order: int) -> str:
        """Synthesise into a temporary file no other synthesis writes.

        Used when a shared synthesis of the same sentence is still running:
        ``TTS.synth()`` would write the sentence's TTS cache file, which the
        running synthesis has open, and truncate it under the reader.

        Args:
            utterance: The sentence to speak.
            ctxt: The TTS plugin's context (voice, language).
            order: The caller's place among syntheses (``SynthGate``).

        Returns:
            str: Path to the synthesised audio file.
        """
        tts = self.plugins.tts
        ext = getattr(tts, "audio_ext", None) or "wav"
        fd, path = tempfile.mkstemp(prefix="tts-", suffix=f".{ext}")
        os.close(fd)
        try:
            with self._synth_gate.turn(order):
                wav, _ = tts.get_tts(utterance, path, **ctxt.synth_kwargs)
        except BaseException:
            _unlink_quietly(path)
            raise
        wav = str(wav)
        with self._synths_lock:
            self._private_wavs[wav] = sorted({path, wav})
        return wav

    def _discard_private(self, wav: str) -> None:
        """Delete ``wav`` if ``_synth_private()`` made it: nobody else reads
        it. A shared TTS cache file is never deleted.

        Args:
            wav: A path ``_synth_shared()`` returned.
        """
        with self._synths_lock:
            paths = self._private_wavs.pop(wav, None)
        for path in paths or ():
            _unlink_quietly(path)

    def _hand_over_private(self, wav: str) -> None:
        """Stop tracking ``wav`` without deleting it: ``get_tts()`` gave it
        to its caller.

        Args:
            wav: A path ``_synth_shared()`` returned.
        """
        with self._synths_lock:
            self._private_wavs.pop(wav, None)

    def _read_tts(self, message: Message, order: Optional[int] = None) -> Tuple[bytes, str]:
        """Synthesise ``message``'s utterance like ``get_tts()`` and read the
        audio, deleting the file afterwards when it was made for this caller
        only (``_synth_private()``).

        Args:
            message: A message whose ``data.utterance`` is the sentence.
            order: The caller's place among syntheses (``SynthGate``).

        Returns:
            Tuple[bytes, str]: The audio, and the path it was read from.
        """
        utterance = message.data['utterance']
        ctxt = self.plugins.tts._get_ctxt({"message": message})
        wav = str(self._synth_shared(utterance, ctxt, order=order))
        try:
            path = self.transform_tts_audio(wav)
            with open(path, "rb") as f:
                return f.read(), path
        finally:
            self._discard_private(wav)

    # prefetch
    def _synth_clients(self, message: Message) -> List[HiveMindClientConnection]:
        """The connected clients a ``speak`` is a reply to and that may ask
        for its audio with ``speak:synth``.

        Mirrors how the agent protocol delivers a response: to the peers its
        destination names, never for a message whose source is a connected
        peer (that is a request on its way in). Only a client whose
        ``allowed_types`` admits ``speak:synth`` could ask for the audio, so
        nobody else costs a synthesis.
        """
        clients = getattr(self.hm_protocol, "clients", None) or {}
        destination = message.context.get("destination") or []
        if not isinstance(destination, list):
            destination = [destination]
        source = message.context.get("source")
        if isinstance(source, str) and source in clients:
            return []
        found = []
        for peer in destination:
            client = clients.get(peer) if isinstance(peer, str) else None
            if client is None:
                continue
            if SYNTH_MSG_TYPE in (getattr(client, "allowed_types", None) or []):
                found.append(client)
        return found

    def _synth_message_for(self, message: Message,
                           client: HiveMindClientConnection) -> Message:
        """The ``speak:synth`` this client is expected to send for ``message``.

        hivemind-core gives a client's bus message the connection's session
        (the one its HELLO set) overlaid with what the message declares, and
        the TTS voice and language come from that session. A client that sent
        ``speak:synth`` before is assumed to send the same language again;
        otherwise the connection's session decides, as it does for a client
        that names only its session id (a Thalovant Mini).

        Two languages are predicted, as the request will resolve them: the
        TTS voice's (the session's, ``TTS._get_ctxt()``) and the dialog
        transformers' (``get_message_lang()``: the request's ``data.lang``,
        else its session's). The reply's own ``data.lang`` is not used: a
        client asks in its own language, whatever the reply was tagged with,
        and dialog transformers that rewrite by language would otherwise give
        the prefetch and the request different sentences, hence different
        cache keys.
        """
        session = client.sess.serialize()
        # hivemind-core gives a non-admin client's session id its own
        # namespace, so even a client that declares "default" never reads the
        # hub's default session; only the id's kind matters here (the session
        # is read from the message unless the id is "default").
        if not getattr(client, "is_admin", False) and session.get("session_id") == "default":
            session["session_id"] = f"{client.peer}:default"
        tts_lang, request_lang = self._synth_langs.get(client.peer) or (None, None)
        if tts_lang:
            session["lang"] = tts_lang
        data = {"utterance": message.data["utterance"]}
        lang = request_lang or session.get("lang")
        if lang:
            data["lang"] = lang
        return Message(SYNTH_MSG_TYPE, data,
                       {"session": session, "source": client.peer,
                        "destination": "audio"})

    def _remember_synth_lang(self, message: Message) -> None:
        """Note the languages a client's own ``speak:synth`` resolves to (the
        TTS voice's and the dialog transformers'), so the next prefetch for
        that client uses the same."""
        self._ensure_synth_state()
        source = message.context.get("source")
        if not isinstance(source, str):
            return
        try:
            tts_lang = self.plugins.tts._get_ctxt({"message": message}).lang
            request_lang = get_message_lang(message)
        except Exception:
            return
        if isinstance(tts_lang, str) and tts_lang:
            self._synth_langs.pop(source, None)
            if len(self._synth_langs) >= SYNTH_RESULT_MAX:
                self._synth_langs.pop(next(iter(self._synth_langs)))
            self._synth_langs[source] = (
                tts_lang, request_lang if isinstance(request_lang, str) else None)

    def handle_speak_prefetch(self, message: Message) -> None:
        """Start synthesising a ``speak`` for the clients that will ask for it.

        Runs on the agent bus thread, so it only queues the work. The result
        lands in the TTS plugin's cache, and in the shared synthesis that the
        client's ``speak:synth`` joins.
        """
        utterance = message.data.get("utterance")
        if not isinstance(utterance, str) or not utterance.strip():
            return
        self._ensure_synth_state()
        for client in self._synth_clients(message):
            with self._synths_lock:
                if self._prefetch_pending >= PREFETCH_MAX_PENDING:
                    LOG.warning("TTS prefetch queue full, not synthesising ahead")
                    return
                self._prefetch_pending += 1
                if self._prefetch_pool is None:
                    workers = int(self.config.get("tts_prefetch_workers", PREFETCH_WORKERS))
                    self._prefetch_pool = ThreadPoolExecutor(
                        max_workers=max(1, workers), thread_name_prefix="tts-prefetch")
                pool = self._prefetch_pool
            order = self._next_synth_order()
            try:
                pool.submit(self._prefetch, self._synth_message_for(message, client), order)
            except Exception as e:
                self._synth_gate.release(order)
                with self._synths_lock:
                    self._prefetch_pending -= 1
                LOG.warning(f"TTS prefetch not started: {e}")

    def _prefetch(self, synth_message: Message, order: int) -> None:
        """Synthesise one sentence ahead, as ``handle_speak_synth`` would.

        Args:
            synth_message: The ``speak:synth`` the client is expected to send.
            order: The sentence's place among syntheses, taken when its
                ``speak`` was seen.
        """
        try:
            lang = get_message_lang(synth_message)
            utterance, _ = self.transform_dialogs(synth_message.data["utterance"], lang)
            ctxt = self.plugins.tts._get_ctxt({"message": synth_message})
            start = time.monotonic()
            if self._synth_shared(utterance, ctxt, prefetch=True, order=order) is None:
                LOG.debug("TTS prefetch skipped, the sentence is already being synthesised")
                return
            LOG.debug(f"TTS prefetched in {time.monotonic() - start:.3f}s for "
                      f"{synth_message.context.get('source')}")
        except Exception as e:
            LOG.warning(f"TTS prefetch failed: {e}")
        finally:
            self._synth_gate.release(order)
            with self._synths_lock:
                self._prefetch_pending -= 1

    def get_b64_tts(self, message: Optional[Message] = None) -> str:
        """
        Generate TTS audio and return it as a Base64-encoded string.

        Args:
            message (Message, optional): A Mycroft Message object containing the 'utterance' key.

        Returns:
            str: Base64-encoded TTS audio data.
        """
        audio, _ = self._read_tts(message)

        s = time.monotonic()
        encoded = pybase64.b64encode(audio).decode("utf-8")
        LOG.debug(f"b64 encoding took: {time.monotonic() - s} seconds")

        return encoded

    def transcribe_b64_audio(self, message: Optional[Message] = None) -> List[Tuple[str, float]]:
        """
        Transcribe Base64-encoded audio data.

        Args:
            message (Message, optional): A Mycroft Message object containing 'audio' (Base64) and optional 'lang'.

        Returns:
            List[Tuple[str, float]]: List of transcribed utterances with confidence scores, or an
            empty list if the payload is malformed or declares an unsupported audio format
            (mirrors the binary STT paths' rejection instead of raising or misreading the bytes).
        """
        b64audio = message.data["audio"]
        lang = message.data.get("lang", self.plugins.stt.lang)
        sample_rate = message.data.get("sample_rate", 16000)
        sample_width = message.data.get("sample_width", 2)

        if not _is_supported_audio_format(sample_rate, sample_width):
            LOG.error(f"Rejecting b64 audio: unsupported format "
                      f"({sample_rate}, {sample_width}), "
                      f"expected: ({SAMPLE_RATE}, {SAMPLE_WIDTH})")
            self.hm_protocol.agent_protocol.bus.emit(
                Message("recognizer_loop:speech.recognition.unknown",
                        {"error": "unsupported_audio_format",
                         "sample_rate": SAMPLE_RATE, "sample_width": SAMPLE_WIDTH}))
            return []

        try:
            s = time.monotonic()
            wav_data = pybase64.b64decode(b64audio)
            LOG.debug(f"b64 decoding took: {time.monotonic() - s} seconds")
        except Exception as e:
            LOG.exception(f"failed to decode b64 audio: {e}")
            self.hm_protocol.agent_protocol.bus.emit(
                Message("recognizer_loop:speech.recognition.unknown",
                        {"error": "invalid_b64_audio"}))
            return []

        audio = AudioData(wav_data, sample_rate, sample_width)
        audio, context = self.transform_audio(audio)
        if context.get("stt_lang") and not message.data.get("lang"):
            lang = context["stt_lang"]
        return self.plugins.stt.transcribe(audio, lang)

    ###############
    def handle_microphone_input(self, bin_data: bytes, sample_rate: int, sample_width: int,
                                client: HiveMindClientConnection) -> None:
        """
        Handle binary audio data input from the microphone.

        Args:
            bin_data (bytes): Raw audio data.
            sample_rate (int): Sample rate of the audio.
            sample_width (int): Sample width of the audio.
            client (HiveMindClientConnection): Connection object for the client sending the data.
        """
        if not _is_supported_audio_format(sample_rate, sample_width):
            # AUDIO-1 §2: refuse the stream instead of dropping it in silence.
            # There is no in-band format negotiation in a raw stream, so a peer
            # that is never told keeps sending into a void.
            if client.peer not in self.refused_streams:
                self.refused_streams.add(client.peer)
                self._reject_audio_format(sample_rate, sample_width, client)
            return

        self.refused_streams.discard(client.peer)
        if client.peer not in self.listeners:
            self.add_listener(client)
        m: FakeMicrophone = self.listeners[client.peer].mic
        m.put_chunk(bin_data)

    def _reject_audio_format(self, sample_rate: int, sample_width: int,
                             client: HiveMindClientConnection) -> None:
        """Refuse an audio payload whose stated format this node can not process.

        HIVEMIND-AUDIO-1 §2: reject rather than misread the bytes. Transcribing
        them anyway gives the peer a plausible but wrong transcript, which is
        worse than an explicit failure.
        """
        LOG.error(f"Rejecting audio from {client.peer}: unsupported format "
                  f"({sample_rate}, {sample_width}), "
                  f"expected: ({SAMPLE_RATE}, {SAMPLE_WIDTH})")
        m = Message("recognizer_loop:speech.recognition.unknown",
                    {"error": "unsupported_audio_format",
                     "sample_rate": SAMPLE_RATE, "sample_width": SAMPLE_WIDTH})
        client.send(HiveMessage(HiveMessageType.BUS, payload=m))

    def handle_stt_transcribe_request(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: str,
                                      client: HiveMindClientConnection) -> None:
        """
        Transcribe binary audio and send a transcription response to the client.
        
        Construct an AudioData object from the provided bytes, run the configured STT engine,
        and emit a "recognizer_loop:transcribe.response" message containing the transcriptions
        and language to the specified client.
        
        Parameters:
            bin_data (bytes): Raw PCM/WAV audio bytes to transcribe.
            sample_rate (int): Sample rate used to interpret the audio bytes.
            sample_width (int): Sample width (bytes per sample) used to interpret the audio bytes.
            lang (str): Language code to pass to the STT engine.
            client (HiveMindClientConnection): Connection to send the transcription response to.
        """
        LOG.debug(f"Received binary STT input: {len(bin_data)} bytes")
        if not _is_supported_audio_format(sample_rate, sample_width):
            self._reject_audio_format(sample_rate, sample_width, client)
            return
        audio = AudioData(bin_data, sample_rate, sample_width)
        audio, context = self.transform_audio(audio)
        if context.get("stt_lang") and not lang:
            lang = context["stt_lang"]
        tx = self.plugins.stt.transcribe(audio, lang)
        m = Message("recognizer_loop:transcribe.response", {"transcriptions": tx, "lang": lang})
        client.send(HiveMessage(HiveMessageType.BUS, payload=m))

    def handle_stt_handle_request(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: str,
                                  client: HiveMindClientConnection) -> None:
        """
        Handle STT utterance transcription and injection into the message bus.

        Args:
            bin_data (bytes): Raw audio data.
            sample_rate (int): Sample rate of the audio.
            sample_width (int): Sample width of the audio.
            lang (str): Language of the audio.
            client (HiveMindClientConnection): Connection object for the client sending the data.
        """
        LOG.debug(f"Received binary STT input: {len(bin_data)} bytes")
        if not _is_supported_audio_format(sample_rate, sample_width):
            self._reject_audio_format(sample_rate, sample_width, client)
            return
        audio = AudioData(bin_data, sample_rate, sample_width)
        audio, audio_context = self.transform_audio(audio)
        if audio_context.get("stt_lang") and not lang:
            lang = audio_context["stt_lang"]
        tx = self.plugins.stt.transcribe(audio, lang)
        if tx:
            utts = [t[0].rstrip(" '\"").lstrip(" '\"") for t in tx]
            utts, context = self.transform_utterances(utts, lang)
            context = {**audio_context, **context}
            context = self.metadata_transformers.transform(context)
            m = Message("recognizer_loop:utterance",
                        {"utterances": utts, "lang": lang},
                        context=context)
            self.hm_protocol.handle_inject_agent_msg(m, client)
        else:
            LOG.info(f"STT transcription error for client: {client.peer}")
            m = Message("recognizer_loop:speech.recognition.unknown")
            client.send(HiveMessage(HiveMessageType.BUS, payload=m))

    def handle_audio_b64(self, message: Message):
        lang = get_message_lang(message)
        transcriptions = self.transcribe_b64_audio(message)
        transcriptions, context = self.transform_utterances([u[0] for u in transcriptions], lang=lang)
        context = self.metadata_transformers.transform(context)
        msg: Message = message.forward("recognizer_loop:utterance",
                                       {"utterances": transcriptions, "lang": lang})
        msg.context.update(context)
        self.hm_protocol.agent_protocol.bus.emit(msg)

    def handle_transcribe_b64(self, message: Message):
        source = message.context.get("source")
        client = self.hm_protocol.clients.get(source)
        if client is None:
            LOG.error(f"Can not reply to recognizer_loop:b64_transcribe: "
                      f"unknown source client '{source}'")
            return
        lang = get_message_lang(message)
        msg: Message = message.reply("recognizer_loop:b64_transcribe.response",
                                     {"lang": lang})
        msg.data["transcriptions"] = self.transcribe_b64_audio(message)
        if msg.context.get("destination") is None:
            msg.context["destination"] = "skills"  # ensure not treated as a broadcast
        payload = HiveMessage(HiveMessageType.BUS, msg)

        client.send(payload)

    def handle_speak_b64(self, message: Message):
        client = self.hm_protocol.clients[message.context["source"]]

        msg: Message = message.reply("speak:b64_audio.response", message.data)
        msg.data["audio"] = self.get_b64_tts(message)
        if msg.context.get("destination") is None:
            msg.context["destination"] = "audio"  # ensure not treated as a broadcast
        payload = HiveMessage(HiveMessageType.BUS, msg)
        client.send(payload)

    # answers in the order asked
    def _take_synth_turn(self, peer: str) -> int:
        """Give a client's ``speak:synth`` its place among that client's
        answers not sent yet.

        With shared and prefetched syntheses, a later sentence is often ready
        first. A satellite plays the audio in the order it arrives (the WAV
        metadata does not say which request it answers), so each answer
        leaves after the earlier ones (``_deliver_answer()``).

        Args:
            peer: The requesting client's peer id.

        Returns:
            int: The request's ticket, unique across clients.
        """
        self._ensure_synth_state()
        timeout = float(self.config.get("tts_join_timeout", SYNTH_JOIN_TIMEOUT))
        with self._synth_turns_cond:
            turns = self._synth_turns.setdefault(peer, SynthTurns())
            ticket = next(self._synth_tickets)
            turns.pending.append(ticket)
            turns.deadlines[ticket] = time.monotonic() + timeout
            return ticket

    def _deliver_answer(self, client: HiveMindClientConnection, ticket: int,
                        payload: Optional[HiveMessage]) -> None:
        """Hand in a request's answer (``None`` when it failed) and send every
        answer of the client that is now in order. Never waits for an
        earlier answer: one not ready yet is parked, and sent by whoever
        completes the answer ahead of it, or when that one's deadline
        (``tts_join_timeout`` after it was asked) passes.

        Args:
            client: The requesting connection.
            ticket: The request's ticket from ``_take_synth_turn()``.
            payload: The binary ``TTS_AUDIO`` message, or ``None``.
        """
        peer = client.peer
        with self._synth_turns_cond:
            turns = self._synth_turns.get(peer)
            late = turns is None or ticket not in turns.pending
            if not late:
                turns.ready[ticket] = payload
        if late:
            if payload is not None:
                LOG.warning(f"speak:synth answer for {peer} sent out of order, "
                            f"after the ones behind it")
                client.send(payload)
            return
        self._flush_answers(client)

    def _flush_answers(self, client: HiveMindClientConnection) -> None:
        """Send the client's answers that are next in order, one thread at a
        time, then arrange for an overdue head to be given up on."""
        peer = client.peer
        with self._synth_turns_cond:
            turns = self._synth_turns.get(peer)
            if turns is None or turns.flushing:
                return
            turns.flushing = True
        while True:
            with self._synth_turns_cond:
                if not turns.pending or turns.pending[0] not in turns.ready:
                    turns.flushing = False
                    if not turns.pending:
                        if self._synth_turns.get(peer) is turns:
                            self._synth_turns.pop(peer, None)
                        return
                    head = turns.pending[0]
                    if turns.ready and turns.timer_for != head:
                        turns.timer_for = head
                        delay = max(0.0, turns.deadlines.get(head, 0.0) - time.monotonic())
                        timer = threading.Timer(delay, self._give_up_on, args=(client, head))
                        timer.daemon = True
                        timer.start()
                    return
                ticket = turns.pending.pop(0)
                turns.deadlines.pop(ticket, None)
                payload = turns.ready.pop(ticket)
            if payload is not None:
                client.send(payload)

    def _give_up_on(self, client: HiveMindClientConnection, ticket: int) -> None:
        """An answer is still owed past its deadline: let the ones behind it
        go. If it comes later, it is sent then (``_deliver_answer()``)."""
        with self._synth_turns_cond:
            turns = self._synth_turns.get(client.peer)
            if turns is None or not turns.pending or turns.pending[0] != ticket \
                    or ticket in turns.ready:
                return
            turns.pending.pop(0)
            turns.deadlines.pop(ticket, None)
        LOG.warning(f"an earlier speak:synth of {client.peer} is still unanswered "
                    f"after its deadline, sending the ones behind it")
        self._flush_answers(client)

    def handle_speak_synth(self, message: Message) -> None:
        """Answer a client's ``speak:synth`` with the sentence's WAV, as a
        binary ``TTS_AUDIO`` message, in the order the client asked.

        Runs on the agent bus thread, which also forwards every bus message
        to the clients (hivemind-ovos-agent-plugin calls its handlers one at
        a time). So it only takes the request's place in the client's order
        and records the request's languages (``_remember_synth_lang()``),
        here, in arrival order, and leaves the synthesis to
        ``_answer_speak_synth()`` on a thread of its own. The bus thread goes
        on forwarding the reply's next sentences, and starting their
        prefetch, meanwhile.

        Args:
            message: The client's ``speak:synth`` (``data.utterance``).
        """
        client = self.hm_protocol.clients[message.context["source"]]
        ticket = self._take_synth_turn(client.peer)
        order = self._next_synth_order()
        self._remember_synth_lang(message)
        claimed = threading.Lock()

        def answer(pooled: bool) -> None:
            # the queued job and the fallback below never both answer
            if claimed.acquire(blocking=False):
                self._answer_speak_synth(message, client, ticket, pooled, order)

        with self._synths_lock:
            queued = self._answers_pending < SYNTH_ANSWER_MAX_PENDING
            if queued:
                self._answers_pending += 1
                if self._answer_pool is None:
                    self._answer_pool = ThreadPoolExecutor(
                        max_workers=SYNTH_ANSWER_WORKERS, thread_name_prefix="tts-answer")
                pool = self._answer_pool
        if queued:
            try:
                pool.submit(answer, True)
                return
            except Exception as e:  # no answer thread: answer here
                LOG.warning(f"speak:synth answer thread unavailable: {e}")
                if not claimed.acquire(blocking=False):
                    return  # queued after all, and already taken
                with self._synths_lock:
                    self._answers_pending -= 1
                self._answer_speak_synth(message, client, ticket, False, order)
                return
        LOG.warning("speak:synth answers queue full, answering on the bus thread")
        answer(False)

    def _answer_speak_synth(self, message: Message, client: HiveMindClientConnection,
                            ticket: int, pooled: bool, order: Optional[int] = None) -> None:
        """Synthesise (or take the shared synthesis of) a ``speak:synth``
        sentence and hand it to ``_deliver_answer()``, which sends it in the
        client's order. The thread never waits for the client's earlier
        answers.

        Args:
            message: The client's ``speak:synth``.
            client: The requesting connection.
            ticket: The request's place in the client's order.
            pooled: True on an answer thread (counted in ``_answers_pending``).
            order: The request's place among syntheses (``SynthGate``).
        """
        self._ensure_synth_state()
        payload = None
        try:
            lang = get_message_lang(message)
            message.data["utterance"], context = self.transform_dialogs(message.data["utterance"], lang)
            bin_data, wav = self._read_tts(message, order)
            metadata = {"lang": lang,
                        "file_name": wav.split("/")[-1],
                        "utterance": message.data["utterance"]}
            metadata.update(context)
            payload = HiveMessage(HiveMessageType.BINARY,
                                  payload=bin_data,
                                  metadata=metadata,
                                  bin_type=HiveMindBinaryPayloadType.TTS_AUDIO)
        except Exception as e:
            LOG.exception(f"speak:synth for {client.peer} failed: {e}")
        finally:
            self._synth_gate.release(order)
            try:
                self._deliver_answer(client, ticket, payload)
            finally:
                if pooled:
                    with self._synths_lock:
                        self._answers_pending -= 1
