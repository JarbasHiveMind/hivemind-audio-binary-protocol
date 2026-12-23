"""TTS prefetch for ``speak:synth`` (config ``tts_prefetch``).

A satellite asks for each reply sentence's audio with ``speak:synth``, one network round trip after the server forwarded
the sentence. ``TTSHandler`` synthesises the sentence as soon as the server forwards it, on one worker thread, and the
later ``speak:synth`` joins that synthesis instead of starting its own. ``AudioBinaryProtocol`` only delegates to it.
Nothing is prefetched while dialog transformers are loaded, or with the TTS cache off.
"""
import os
import threading
from concurrent.futures import Future
from typing import Any, Dict, Iterable, Optional, Set, Tuple

from ovos_bus_client.message import Message
from ovos_bus_client.util import get_message_lang
from ovos_plugin_manager.utils.tts_cache import hash_sentence
from ovos_utils.log import LOG

from hivemind_audio_binary_protocol.asr_handler import SerialWorker


class TTSHost:
    """What ``TTSHandler`` needs from the protocol that owns it (``AudioBinaryProtocol`` provides all of it)."""

    plugins: Any  # ``.tts`` is the TTS plugin
    hm_protocol: Any  # ``.clients`` maps a peer to its connection
    dialog_transformers: Any  # ``.plugins`` lists the loaded dialog transformers

    def transform_tts_audio(self, wav: str) -> str:
        """Run the TTS transformers over a synthesised file (on a copy)."""
        raise NotImplementedError


class TTSHandler:
    """Synthesises reply sentences ahead of their ``speak:synth``, one per sentence and voice.

    The engine runs one synthesis at a time, because a TTS plugin does not have
    to be thread-safe. A request goes before every prefetch that has not started.
    A sentence that is in the TTS cache needs no engine and does not wait.
    """

    def __init__(self, host: TTSHost) -> None:
        """
        Args:
            host: The protocol that owns this handler.
        """
        self.host = host
        # a daemon thread: a synthesis that hangs or waits must not hold the
        # process at exit. Unbounded, so that ``speak`` is never blocked.
        self.worker = SerialWorker("tts", max_pending=0)
        #: The syntheses queued or running ahead, by ``get_cache_key()``.
        self.synths: Dict[Tuple[str, str], Future] = {}
        #: The peers each of ``synths`` is for.
        self.peers: Dict[Tuple[str, str], Set[str]] = {}
        self.lock = threading.Lock()
        #: Guards ``busy`` (a call is in the engine) and ``asking`` (requests waiting for it).
        self.engine = threading.Condition()
        self.busy = False
        self.asking = 0

    @staticmethod
    def get_cache_key(utterance: str, ctxt: Any) -> Tuple[str, str]:
        """The sentence and voice a synthesis is for, as the TTS cache keys it."""
        return str(ctxt.tts_id), hash_sentence(utterance)

    def get_tts(self, message: Message) -> str:
        """Generate TTS audio for ``message``'s utterance, joining a synthesis ahead when there is one.

        Args:
            message: A Message with an ``utterance`` in its data.

        Returns:
            str: Path to the generated audio file, after the TTS transformers.
        """
        utterance = message.data['utterance']
        tts = self.host.plugins.tts
        ctxt = tts._get_ctxt({"message": message, "lang": get_message_lang(message)})
        wav = None
        with self.lock:
            ahead = self.synths.get(self.get_cache_key(utterance, ctxt))
        # a prefetch still queued is cancelled and done here instead; one the
        # worker has taken is the same work, so wait for it
        if ahead is not None and not ahead.cancel():
            try:
                made = ahead.result()
                wav = made[0] if made else None
            except Exception as e:
                LOG.warning(f"prefetched TTS failed ({e!r}), synthesising again")
        if wav is None:
            wav, _ = self._synth(utterance, ctxt)
        wav = str(self.host.transform_tts_audio(str(wav)))
        if not os.path.getsize(wav):
            raise RuntimeError(f"the TTS engine wrote an empty file: {wav}")
        return wav

    def synth_ahead(self, utterance: str, ctxt: Any, peers: Iterable[str]) -> None:
        """Queue the synthesis of ``utterance`` unless one is already queued or
        running for the same sentence and voice. One runs at a time.

        Args:
            utterance: The sentence.
            ctxt: The TTS plugin's context (voice, language).
            peers: Who may ask for the audio. A synthesis still queued when all
                of them have disconnected is not run.
        """
        key = self.get_cache_key(utterance, ctxt)
        with self.lock:
            if key in self.synths:
                self.peers[key].update(peers)
                return
            self.peers[key] = set(peers)
            future = self.synths[key] = Future()

        def forget(done: Future) -> None:
            with self.lock:
                if self.synths.get(key) is done:
                    del self.synths[key]
                    del self.peers[key]

        future.add_done_callback(forget)

        def job() -> None:
            if not future.set_running_or_notify_cancel():
                return  # a request cancelled it and does the work itself
            try:
                future.set_result(self._synth(utterance, ctxt, key))
            except BaseException as e:  # a request may be waiting for the future
                future.set_exception(e)

        self.worker.submit(job)

    def _synth(self, utterance: str, ctxt: Any, ahead: Optional[Tuple[str, str]] = None) -> Optional[tuple]:
        """Return the cached audio, or call the engine when no other call is in it.

        Args:
            utterance: The sentence.
            ctxt: The TTS plugin's context.
            ahead: The key of a prefetch, which lets every waiting request go
                first and is skipped when its peers have disconnected. None for
                a request.

        Returns:
            What the plugin's ``synth`` returns, or None for a skipped prefetch.
        """
        # read the entry here: tts.synth outside the gate would run the engine
        # if the entry were evicted between a check and the call. An entry is
        # added only after its file is written.
        tts = self.host.plugins.tts
        if tts.enable_cache:
            try:
                return ctxt.get_from_cache(utterance, tts.audio_ext, tts.config)
            except (FileNotFoundError, KeyError):
                pass  # not cached, or evicted just now
        with self.engine:
            if ahead is None:
                self.asking += 1
            self.engine.wait_for(lambda: not self.busy and not (ahead and self.asking))
            if ahead is None:
                self.asking -= 1
            self.busy = True
        try:
            if ahead:
                clients = self.host.hm_protocol.clients
                with self.lock:
                    if not any(peer in clients for peer in self.peers[ahead]):
                        return None
            return self.host.plugins.tts.synth(utterance, ctxt)
        finally:
            with self.engine:
                self.busy = False
                self.engine.notify_all()

    def prefetch(self, message: Message) -> None:
        """Queue a reply sentence's synthesis as the server forwards it, when a
        client it goes to may ask for the audio with ``speak:synth``.

        The client's later ``speak:synth`` then joins it (``get_tts``)
        instead of starting the TTS one network round trip later.

        Args:
            message: A ``speak`` or ``ovos.utterance.speak`` from the agent.
        """
        # this runs on the thread that delivers every ``speak``, which a dialog
        # transformer would hold for as long as it takes
        if self.host.dialog_transformers.plugins:
            return
        # without the TTS cache a finished synthesis can not be reused
        if not self.host.plugins.tts.enable_cache:
            return
        utterance = message.data.get("utterance")
        clients = getattr(self.host.hm_protocol, "clients", None) or {}
        peers = message.context.get("destination") or []
        if isinstance(peers, str):
            peers = [peers]
        peers = [p for p in peers
                 if isinstance(p, str) and "speak:synth" in getattr(clients.get(p), "allowed_types", ())]
        if not utterance or not peers:
            return
        # the request the client will send: same session, so the same voice
        synth = Message("speak:synth", {"utterance": utterance}, message.context)
        self.synth_ahead(utterance, self.host.plugins.tts._get_ctxt({"message": synth, "lang": get_message_lang(synth)}), peers)
