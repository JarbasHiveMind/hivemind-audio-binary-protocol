"""Binary speech recognition, run off the transport thread.

hivemind-core calls ``handle_binary_message`` on the thread that reads a
connection. ``ASRHandler`` checks the stated audio format there and hands the
transcription to one worker thread, so the transport keeps serving every
connection while the STT runs. ``AudioBinaryProtocol`` only delegates to it.

With ``stt_incremental`` on, the handler also owns the speculative transcription
(``incremental.IncrementalSTT``): it starts the engine, takes the speculation an
upload stands for, and uses it in place of a whole transcription when it can.
"""
import os
import threading
from collections import Counter
from queue import Queue
from typing import Any, Callable, Dict, List, Optional, Tuple

from hivemind_bus_client.message import HiveMessage, HiveMessageType
from hivemind_core.protocol import HiveMindClientConnection
from ovos_bus_client.message import Message
from ovos_plugin_manager.utils.audio import AudioData
from ovos_utils.log import LOG

from hivemind_audio_binary_protocol.completeness import ReleasePolicy
from hivemind_audio_binary_protocol.incremental import (DEFAULT_COOLDOWN_SECONDS, DEFAULT_MAX_SPECULATIONS,
                                                        DEFAULT_MAX_TAIL_MS, DEFAULT_MIN_AUDIO_MS,
                                                        DEFAULT_QUIET_MS, DEFAULT_SLOW_MS, DEFAULT_WAIT_SECONDS,
                                                        MAX_PENDING_SPECULATIONS, PROVEN_LANGS, IncrementalSTT,
                                                        Speculation, install_tap, remove_tap)


#: Binary STT requests waiting for the STT thread. When this many wait, the
#: transport thread that delivers the next one blocks until one is taken, as
#: it did when it ran the STT itself: a peer can not queue unbounded audio.
STT_MAX_PENDING = 8


class SerialWorker:
    """Runs jobs one at a time, in the order they were given, on a daemon
    thread of its own.

    Binary STT requests are handed here by the transport thread that decoded
    them (hivemind-core calls ``handle_binary_message`` on it), so the
    transport goes back to reading and writing every connection while the
    STT runs. One thread keeps the STT plugin's calls as serial as they were
    on the transport thread, and keeps a client's transcriptions in the
    order it sent its audio.
    """

    def __init__(self, name: str, max_pending: int = STT_MAX_PENDING) -> None:
        """
        Args:
            name: The worker thread's name.
            max_pending: Jobs that may wait; ``submit`` blocks beyond that.
        """
        self._jobs: "Queue[Callable[[], None]]" = Queue(maxsize=max_pending)
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def submit(self, job: Callable[[], None]) -> None:
        """Queue ``job``; blocks while ``max_pending`` jobs already wait."""
        self._jobs.put(job)

    def join(self) -> None:
        """Wait until every job given so far has run."""
        self._jobs.join()

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            try:
                job()
            except Exception as e:  # a job reports its own failure
                LOG.exception(f"binary STT job failed: {e}")
            finally:
                self._jobs.task_done()


class ASRHost:
    """What ``ASRHandler`` needs from the protocol that owns it (``AudioBinaryProtocol`` provides all of it)."""

    plugins: Any  # ``.stt`` is the STT plugin
    config: Dict[str, Any]  # the plugin's config block
    hm_protocol: Any  # ``handle_inject_agent_msg`` injects an utterance for a client
    metadata_transformers: Any  # ``.transform(context)``
    audio_transformers: Any  # ``.plugins`` is empty when none is configured

    def accepts_audio_format(self, sample_rate: int, sample_width: int, client: HiveMindClientConnection) -> bool:
        """True when the stated format can be processed; otherwise the peer was told and this is False."""
        raise NotImplementedError

    def transform_audio(self, audio: AudioData) -> Tuple[AudioData, Dict[str, Any]]:
        """Run the audio transformers."""
        raise NotImplementedError

    def transform_utterances(self, utterances: list, lang: str) -> Tuple[list, Dict[str, Any]]:
        """Run the utterance transformers."""
        raise NotImplementedError

    def owns_connection(self, client: Optional[HiveMindClientConnection]) -> bool:
        """True when ``client`` is a connection of the hub this protocol serves."""
        raise NotImplementedError

    def admit_binary(self, client: HiveMindClientConnection, audio: bytes) -> bool:
        """Whether the hub's binary admission lets ``audio`` from ``client`` in."""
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
        #: The speculative transcription engine; ``None`` unless ``stt_incremental`` is on.
        self.incremental: Optional[IncrementalSTT] = None
        #: ``release_on_complete``: whether the words are flagged ``"complete"`` (off unless configured), built on first use.
        self._release: Optional[ReleasePolicy] = None
        #: How many answers were flagged complete or not (``True``/``False``); counts only, never the words.
        self.release_counts: "Counter[bool]" = Counter()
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

    def release_policy(self) -> ReleasePolicy:
        """The ``release_*`` settings of the plugin's config block (``completeness.ReleasePolicy``), read once."""
        policy = self._release
        if policy is None:
            policy = self._release = ReleasePolicy.from_config(getattr(self.host, "config", None) or {})
            if policy.enabled:
                LOG.info("release_on_complete is on: a satellite is told when the words read as a complete request")
        return policy

    def run(self, job: Callable[[], None], on_error: Callable[[], None],
            client: HiveMindClientConnection) -> None:
        """Run ``job`` on the STT thread; on an exception, log it and run
        ``on_error`` to tell the peer, instead of failing its connection.

        Args:
            job: Transcribes and replies.
            on_error: Tells the peer nothing was transcribed.
            client: The requesting connection, for the log.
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

        self.worker.submit(guarded)

    def handle_transcribe_request(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: str,
                                  client: HiveMindClientConnection) -> None:
        """
        Transcribe binary audio and send a transcription response to the client.

        Called on the transport thread, which only checks the stated format
        here: the transcription runs on the STT thread (``run``), so the
        transport keeps serving every connection meanwhile.

        Construct an AudioData object from the provided bytes, run the configured STT engine,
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

        def failed() -> None:
            m = Message("recognizer_loop:transcribe.response",
                        {"transcriptions": [], "lang": lang, "error": "stt_failed"})
            client.send(HiveMessage(HiveMessageType.BUS, payload=m))

        if self.on_transcribe_request is not None:
            self.on_transcribe_request(client)
        spec = self.take_speculation(bin_data, lang, client)
        self.run(lambda: self._transcribe_and_reply(bin_data, sample_rate, sample_width, lang, client, spec),
                 failed, client)

    def _transcribe_and_reply(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: str,
                              client: HiveMindClientConnection,
                              spec: Optional[Speculation] = None) -> None:
        """The STT thread's half of ``handle_transcribe_request``."""
        tx, lang, _ = self.transcription_of(bin_data, sample_rate, sample_width, lang, spec)
        data: Dict[str, Any] = {"transcriptions": tx, "lang": lang}
        complete = self.release_policy().check(tx, lang)
        if complete is not None:
            data["complete"] = complete
            self.release_counts[complete] += 1
        m = Message("recognizer_loop:transcribe.response", data)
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

        Called on the transport thread, which only checks the stated format
        here: the transcription runs on the STT thread (``run``). An STT
        failure is answered like an empty transcription, with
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

        spec = self.take_speculation(bin_data, lang, client)
        self.run(lambda: self._transcribe_and_handle(bin_data, sample_rate, sample_width, lang, client, spec),
                 failed, client)

    def _transcribe_and_handle(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: str,
                               client: HiveMindClientConnection,
                               spec: Optional[Speculation] = None) -> None:
        """The STT thread's half of ``handle_handle_request``."""
        host = self.host
        tx, lang, audio_context = self.transcription_of(bin_data, sample_rate, sample_width, lang, spec)
        if tx:
            utts = [t[0].rstrip(" '\"").lstrip(" '\"") for t in tx]
            utts, context = host.transform_utterances(utts, lang)
            context = {**audio_context, **context}
            context = host.metadata_transformers.transform(context)
            m = Message("recognizer_loop:utterance",
                        {"utterances": utts, "lang": lang},
                        context=context)
            if getattr(client, "disconnected", False) is True:
                LOG.info(f"dropping the STT utterance of a client that disconnected: {client.peer}")
                return
            host.hm_protocol.handle_inject_agent_msg(m, client)
        else:
            LOG.info(f"STT transcription error for client: {client.peer}")
            m = Message("recognizer_loop:speech.recognition.unknown")
            client.send(HiveMessage(HiveMessageType.BUS, payload=m))

    def decode(self, bin_data: bytes, sample_rate: int, sample_width: int,
               lang: Optional[str]) -> Tuple[List[Tuple[str, float]], Optional[str], Dict]:
        """Transcribe ``bin_data``: the audio transformers, then the STT plugin.

        Args:
            bin_data: Raw PCM.
            sample_rate: Its sample rate.
            sample_width: Its sample width.
            lang: The language asked for, or ``None`` to take the audio transformers' pick.

        Returns:
            The transcriptions, the language they are in, and the audio transformers' context.
        """
        audio = AudioData(bin_data, sample_rate, sample_width)
        audio, context = self.host.transform_audio(audio)
        if context.get("stt_lang") and not lang:
            lang = context["stt_lang"]
        return self.host.plugins.stt.transcribe(audio, lang), lang, context

    def take_speculation(self, bin_data: bytes, lang: Optional[str],
                         client: HiveMindClientConnection) -> Optional[Speculation]:
        """The transcription already started on this upload's audio, if only quiet followed it.

        Called on the transport thread when the upload is in; it compares bytes and does no recognition.

        Args:
            bin_data: The whole upload.
            lang: The request's language.
            client: The uploading connection.

        Returns:
            The speculation to wait for, or ``None``: transcribe the upload whole.
        """
        incremental = self.incremental
        if incremental is None:
            return None
        try:
            return incremental.take(client.peer, bin_data, lang)
        except Exception as e:  # an optimisation must not fail the question
            LOG.warning(f"stt_incremental: {type(e).__name__} taking the speculation, transcribing whole")
            return None

    def transcription_of(self, bin_data: bytes, sample_rate: int, sample_width: int, lang: Optional[str],
                         spec: Optional[Speculation]) -> Tuple[List[Tuple[str, float]], Optional[str], Dict]:
        """The upload's transcription: the speculation's when there is one and it worked, else a whole one.

        Args:
            bin_data: The whole upload.
            sample_rate: Its sample rate.
            sample_width: Its sample width.
            lang: The request's language.
            spec: The speculation ``take_speculation`` returned.

        Returns:
            Transcriptions, language, audio context, as ``decode``.
        """
        incremental = self.incremental  # read once: stop_incremental() may clear it while this job waits in the queue
        if spec is not None and incremental is not None:
            out = None
            try:
                out = incremental.result(spec)
            except Exception as e:  # it failed or never came: do what the one-shot path does
                incremental.missed()
                LOG.warning(f"stt_incremental: the speculation failed ({type(e).__name__}), transcribing whole")
            if out is not None:
                if any((text or "").strip() for text, _ in (out[0] or [])):
                    incremental.hit()
                    LOG.info(f"stt_incremental: used the transcription started "
                             f"{incremental.head_start(spec, len(bin_data) - len(spec.audio))} ms before the upload ended")
                    return out
                # parakeet sometimes returns nothing for a prefix that ends right after the speech
                incremental.stats["empty"] += 1
                LOG.warning("stt_incremental: the speculation heard nothing, transcribing whole")
        return self.decode(bin_data, sample_rate, sample_width, lang)

    def start_incremental(self) -> None:
        """Switch on ``stt_incremental``: transcribe a question's audio while its upload is still arriving.

        Not started when audio transformers are configured: they may change the audio or pick the language from
        all of it, which a transcription of the audio so far could not honour.
        """
        host = self.host
        if host.audio_transformers is not None and host.audio_transformers.plugins:
            LOG.warning("stt_incremental is on but audio_transformers are configured: "
                        "questions are transcribed whole")
            return
        cfg = host.config
        self.incremental = IncrementalSTT(
            self.decode,
            quiet_ms=int(cfg.get("stt_incremental_quiet_ms", DEFAULT_QUIET_MS)),
            max_speculations=int(cfg.get("stt_incremental_max_speculations", DEFAULT_MAX_SPECULATIONS)),
            max_tail_ms=int(cfg.get("stt_incremental_max_tail_ms", DEFAULT_MAX_TAIL_MS)),
            min_audio_ms=int(cfg.get("stt_incremental_min_audio_ms", DEFAULT_MIN_AUDIO_MS)),
            langs=self.incremental_langs(cfg),
            max_pending=int(cfg.get("stt_incremental_max_pending", MAX_PENDING_SPECULATIONS)),
            wait_seconds=float(cfg.get("stt_incremental_wait_ms", DEFAULT_WAIT_SECONDS * 1000)) / 1000.0,
            slow_ms=int(cfg.get("stt_incremental_slow_ms", DEFAULT_SLOW_MS)),
            cooldown_seconds=float(cfg.get("stt_incremental_cooldown_s", DEFAULT_COOLDOWN_SECONDS)),
            owns=host.owns_connection, admit=host.admit_binary)
        install_tap(self.incremental)
        LOG.info("stt_incremental is on: a question is transcribed when its audio goes quiet, before its upload ends")

    @staticmethod
    def incremental_langs(cfg: Dict[str, Any]) -> List[str]:
        """The languages ``stt_incremental`` follows.

        Args:
            cfg: The plugin's config block.

        Returns:
            ``stt_incremental_langs`` (a list or comma separated string, or env
            ``HIVEMIND_AUDIO_STT_INCREMENTAL_LANGS``); ``PROVEN_LANGS`` when none is given; an empty list, which
            follows every language, for ``*``.
        """
        langs = cfg.get("stt_incremental_langs") or os.environ.get("HIVEMIND_AUDIO_STT_INCREMENTAL_LANGS", "")
        if isinstance(langs, str):
            langs = langs.split(",")
        langs = [str(x).strip() for x in langs if str(x).strip()]
        if "*" in langs:
            return []
        return langs or list(PROVEN_LANGS)

    def stop_incremental(self) -> None:
        """Stop following uploads (used by tests and when the protocol is torn down)."""
        engine, self.incremental = self.incremental, None
        if engine is not None:
            remove_tap(engine)
            engine.shutdown()

    def drop(self, peer: str) -> None:
        """Forget the upload a disconnected peer was making.

        Args:
            peer: The disconnected connection's peer name.
        """
        incremental = self.incremental
        if incremental is not None:
            incremental.drop(peer)
