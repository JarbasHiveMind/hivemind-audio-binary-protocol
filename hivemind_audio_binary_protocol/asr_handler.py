"""Binary speech recognition, run off the transport thread.

hivemind-core calls ``handle_binary_message`` on the thread that reads a
connection. ``ASRHandler`` checks the stated audio format there and hands the
transcription to one worker thread. For a transcription request the transport
goes on serving every connection while the STT runs. A handle request makes the
transport wait, so its utterance reaches the agent bus before anything the peer
sent after it (HIVEMIND-BRIDGE-1 §6). ``AudioBinaryProtocol`` only delegates to
it.
"""
import threading
from queue import Queue
from typing import Any, Callable, Dict, List, Optional, Tuple

from hivemind_bus_client.message import HiveMessage, HiveMessageType
from hivemind_core.protocol import HiveMindClientConnection
from ovos_bus_client.message import Message
from ovos_plugin_manager.utils.audio import AudioData
from ovos_utils.log import LOG

from hivemind_audio_binary_protocol.audio_format import speech


#: Binary STT requests waiting for the STT thread. When this many wait, the
#: transport thread that delivers the next one blocks until one is taken, as
#: it did when it ran the STT itself: a peer can not queue unbounded audio.
STT_MAX_PENDING = 8


def words(transcriptions: Optional[List[Tuple[str, float]]]) -> List[Tuple[str, float]]:
    """The transcriptions that hold a word: an engine can report "nothing" as an empty text."""
    return [t for t in transcriptions or [] if t[0] and t[0].strip(" '\"")]


class SerialWorker:
    """Runs jobs one at a time, in the order they were given, on a daemon
    thread of its own.

    Binary STT requests are handed here by the transport thread that decoded
    them (hivemind-core calls ``handle_binary_message`` on it). One thread
    keeps the STT plugin's calls serial, and keeps a client's transcriptions
    in the order it sent its audio. The thread outlives any job, because a
    caller can be waiting for it.
    """

    def __init__(self, name: str, max_pending: int = STT_MAX_PENDING) -> None:
        """
        Args:
            name: The worker thread's name.
            max_pending: Jobs that may wait; ``submit`` blocks beyond that.
        """
        self._jobs: "Queue[Tuple[Callable[[], None], threading.Event]]" = Queue(maxsize=max_pending)
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def submit(self, job: Callable[[], None]) -> threading.Event:
        """Queue ``job``; blocks while ``max_pending`` jobs already wait.

        Returns:
            threading.Event: Set when the job has run, whether or not it failed.
        """
        done = threading.Event()
        self._jobs.put((job, done))
        return done

    def join(self) -> None:
        """Wait until every job given so far has run."""
        self._jobs.join()

    def _run(self) -> None:
        while True:
            job, done = self._jobs.get()
            try:
                job()
            except BaseException as e:  # SystemExit from a plugin would end the thread
                LOG.exception(f"binary STT job failed: {e!r}")
            finally:
                done.set()
                self._jobs.task_done()


class ASRHost:
    """What ``ASRHandler`` needs from the protocol that owns it (``AudioBinaryProtocol`` provides all of it)."""

    plugins: Any  # ``.stt`` is the STT plugin
    hm_protocol: Any  # ``handle_inject_agent_msg`` injects an utterance for a client
    metadata_transformers: Any  # ``.transform(context)``

    def accepts_audio_format(self, sample_rate: int, sample_width: int, client: HiveMindClientConnection) -> bool:
        """True when the stated format can be converted; otherwise the peer was told and this is False."""
        raise NotImplementedError

    def transform_audio(self, audio: AudioData) -> Tuple[AudioData, Dict[str, Any]]:
        """Run the audio transformers."""
        raise NotImplementedError

    def transform_utterances(self, utterances: list, lang: str) -> Tuple[list, Dict[str, Any]]:
        """Run the utterance transformers."""
        raise NotImplementedError


class ASRHandler:
    """Runs a client's binary STT requests on one worker thread, in the order they came."""

    def __init__(self, host: ASRHost) -> None:
        """
        Args:
            host: The protocol that owns this handler.
        """
        self.host = host
        self._worker: Optional[SerialWorker] = None
        self._worker_lock = threading.Lock()
        #: Called with the client, on the transport thread, for each ``handle_transcribe_request`` whose
        #: format is accepted, before its audio is queued. For a feature that must be ready before the
        #: question this request leads to can arrive.
        self.on_transcribe_request: Optional[Callable[[HiveMindClientConnection], None]] = None
        #: Called with the client and the transcriptions, on the STT thread, once a
        #: ``handle_transcribe_request`` has been answered, so nothing it does delays the words.
        self.on_transcribed: Optional[Callable[[HiveMindClientConnection, List[Tuple[str, float]]], None]] = None

    @property
    def worker(self) -> SerialWorker:
        """The thread that runs the binary STT requests, started on first use."""
        worker = self._worker
        if worker is None:
            with self._worker_lock:
                worker = self._worker
                if worker is None:
                    worker = self._worker = SerialWorker("binary-stt")
        return worker

    def run(self, job: Callable[[], None], on_error: Callable[[], None],
            client: HiveMindClientConnection) -> threading.Event:
        """Run ``job`` on the STT thread; on an exception, log it and run
        ``on_error`` to tell the peer, instead of failing its connection.

        Args:
            job: Transcribes and replies.
            on_error: Tells the peer nothing was transcribed.
            client: The requesting connection, for the log.

        Returns:
            threading.Event: Set when the job has run.
        """
        def guarded() -> None:
            try:
                job()
            except Exception as e:
                LOG.exception(f"STT failed for {client.peer}: {e}")
                try:
                    on_error()
                except Exception as e2:
                    LOG.error(f"could not tell {client.peer} its STT failed: {e2}")

        return self.worker.submit(guarded)

    def handle_transcribe_request(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: str,
                                  client: HiveMindClientConnection) -> None:
        """
        Transcribe binary audio and send a transcription response to the client.

        Called on the transport thread, which only checks the stated format
        here: the transcription runs on the STT thread (``run``), so the
        transport keeps serving every connection meanwhile.

        Convert the audio to the format that the STT engine gets, run the engine,
        and emit a "recognizer_loop:transcribe.response" message containing the transcriptions
        and language to the specified client. An STT failure answers with no
        transcriptions and ``"error": "stt_failed"``.

        Parameters:
            bin_data (bytes): Raw PCM/WAV audio bytes to transcribe.
            sample_rate (int): Sample rate used to interpret the audio bytes.
            sample_width (int): Sample width (bytes per sample) used to interpret the audio bytes.
            lang (str): Language code to pass to the STT engine.
            client (HiveMindClientConnection): Connection to send the transcription response to.
        """
        LOG.debug(f"Received binary STT input: {len(bin_data)} bytes")
        if not self.host.accepts_audio_format(sample_rate, sample_width, client):
            return

        answer = {"lang": lang}

        def failed() -> None:
            m = Message("recognizer_loop:transcribe.response",
                        {"transcriptions": [], "lang": answer["lang"] or self.host.plugins.stt.lang,
                         "error": "stt_failed"})
            client.send(HiveMessage(HiveMessageType.BUS, payload=m))

        if self.on_transcribe_request is not None:
            try:
                self.on_transcribe_request(client)
            except Exception as e:  # the hook must not fail the connection or lose the request
                LOG.exception(f"on_transcribe_request failed for {client.peer}: {e}")
        self.run(lambda: self._transcribe_and_reply(bin_data, sample_rate, sample_width, answer, client),
                 failed, client)

    def _transcribe_and_reply(self, bin_data: bytes, sample_rate: int, sample_width: int, answer: Dict[str, str],
                              client: HiveMindClientConnection) -> None:
        """The STT thread's half of ``handle_transcribe_request``."""
        audio = speech(bin_data, sample_rate, sample_width)
        audio, context = self.host.transform_audio(audio)
        lang = answer["lang"] = answer["lang"] or context.get("stt_lang") or self.host.plugins.stt.lang
        tx = words(self.host.plugins.stt.transcribe(audio, lang))
        m = Message("recognizer_loop:transcribe.response", {"transcriptions": tx, "lang": lang})
        client.send(HiveMessage(HiveMessageType.BUS, payload=m))
        if self.on_transcribed is not None:
            try:
                self.on_transcribed(client, tx)
            except Exception as e:  # the client has its answer: a failing hook must not send it a second one
                LOG.exception(f"on_transcribed failed for {client.peer}: {e}")

    def handle_handle_request(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: str,
                              client: HiveMindClientConnection) -> None:
        """
        Handle STT utterance transcription and injection into the message bus.

        Called on the transport thread, which waits here while the STT thread
        (``run``) transcribes and injects. The peer's next message is read only
        after the utterance is on the agent bus, so a stop can not overtake the
        speech sent before it (HIVEMIND-BRIDGE-1 §6). An STT failure is
        answered like an empty transcription, with
        ``recognizer_loop:speech.recognition.unknown``.

        Args:
            bin_data (bytes): Raw audio data.
            sample_rate (int): Sample rate of the audio.
            sample_width (int): Sample width of the audio.
            lang (str): Language of the audio.
            client (HiveMindClientConnection): Connection object for the client sending the data.
        """
        LOG.debug(f"Received binary STT input: {len(bin_data)} bytes")
        if not self.host.accepts_audio_format(sample_rate, sample_width, client):
            return

        def failed() -> None:
            m = Message("recognizer_loop:speech.recognition.unknown", {"error": "stt_failed"})
            client.send(HiveMessage(HiveMessageType.BUS, payload=m))

        self.run(lambda: self._transcribe_and_handle(bin_data, sample_rate, sample_width, lang, client),
                 failed, client).wait()

    def _transcribe_and_handle(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: str,
                               client: HiveMindClientConnection) -> None:
        """The STT thread's half of ``handle_handle_request``."""
        host = self.host
        audio = speech(bin_data, sample_rate, sample_width)
        audio, audio_context = host.transform_audio(audio)
        lang = lang or audio_context.get("stt_lang") or host.plugins.stt.lang
        tx = words(host.plugins.stt.transcribe(audio, lang))
        if tx:
            utts = [t[0].rstrip(" '\"").lstrip(" '\"") for t in tx]
            utts, context = host.transform_utterances(utts, lang)
            context = {**audio_context, **context}
            context = host.metadata_transformers.transform(context)
            m = Message("recognizer_loop:utterance",
                        {"utterances": utts, "lang": lang},
                        context=context)
            host.hm_protocol.handle_inject_agent_msg(m, client)
        else:
            LOG.info(f"No words heard from client: {client.peer}")
            m = Message("recognizer_loop:speech.recognition.unknown")
            client.send(HiveMessage(HiveMessageType.BUS, payload=m))
