"""TTS prefetch for ``speak:synth`` (config ``tts_prefetch``).

A satellite asks for each reply sentence's audio with ``speak:synth``, one network round trip after the hub forwarded
the sentence. ``TTSHandler`` synthesises the sentence as soon as the hub forwards it, on one worker thread, and the
later ``speak:synth`` joins that synthesis instead of starting its own. ``AudioBinaryProtocol`` only delegates to it.
"""
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Dict, Tuple

from ovos_bus_client.message import Message
from ovos_bus_client.util import get_message_lang
from ovos_plugin_manager.utils.tts_cache import hash_sentence
from ovos_utils.log import LOG


#: Prefetched sentences queued or running at once; past it a reply is not synthesised ahead.
MAX_PENDING_PREFETCH = 8


class TTSHost:
    """What ``TTSHandler`` needs from the protocol that owns it (``AudioBinaryProtocol`` provides all of it)."""

    plugins: Any  # ``.tts`` is the TTS plugin
    hm_protocol: Any  # ``.clients`` maps a peer to its connection

    def transform_dialogs(self, utterance: str, lang: str) -> Tuple[str, Dict]:
        """Run the dialog transformers over a sentence."""
        raise NotImplementedError

    def transform_tts_audio(self, wav: str) -> str:
        """Run the TTS transformers over a synthesised file (on a copy)."""
        raise NotImplementedError


class TTSHandler:
    """Synthesises reply sentences ahead of their ``speak:synth``, one at a time, one per sentence and voice."""

    def __init__(self, host: TTSHost) -> None:
        """
        Args:
            host: The protocol that owns this handler.
        """
        self.host = host
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tts")
        #: The syntheses queued or running ahead, by ``get_cache_key()``.
        self.synths: Dict[Tuple[str, str], Future] = {}
        self.lock = threading.Lock()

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
        ctxt = tts._get_ctxt({"message": message})
        wav = None
        with self.lock:
            ahead = self.synths.get(self.get_cache_key(utterance, ctxt))
        # a prefetch still queued is cancelled and done here instead; one
        # already running is the same work, so wait for it
        if ahead is not None and not ahead.cancel():
            try:
                wav, _ = ahead.result()
            except Exception as e:
                LOG.warning(f"prefetched TTS failed ({e!r}), synthesising again")
        if wav is None:
            wav, _ = tts.synth(utterance, ctxt)
        return self.host.transform_tts_audio(str(wav))

    def synth_ahead(self, utterance: str, ctxt: Any) -> None:
        """Queue the synthesis of ``utterance`` unless one is already queued or
        running for the same sentence and voice. One runs at a time.

        Args:
            utterance: The sentence, after dialog transformers.
            ctxt: The TTS plugin's context (voice, language).
        """
        key = self.get_cache_key(utterance, ctxt)
        with self.lock:
            if key in self.synths or len(self.synths) >= MAX_PENDING_PREFETCH:
                return  # one is queued already, or the pool is behind: speak:synth then synthesises on its own
            future = self.synths[key] = self.pool.submit(self.host.plugins.tts.synth, utterance, ctxt)

        def forget(done: Future) -> None:
            with self.lock:
                if self.synths.get(key) is done:
                    del self.synths[key]

        future.add_done_callback(forget)

    def prefetch(self, message: Message) -> None:
        """Queue a reply sentence's synthesis as the hub forwards it, when a
        client it goes to may ask for the audio with ``speak:synth``.

        The client's later ``speak:synth`` then joins it (``get_tts``)
        instead of starting the TTS one network round trip later.

        Args:
            message: A ``speak`` or ``ovos.utterance.speak`` from the agent.
        """
        utterance = message.data.get("utterance")
        clients = getattr(self.host.hm_protocol, "clients", None) or {}
        peers = message.context.get("destination") or []
        if isinstance(peers, str):
            peers = [peers]
        if not utterance or not any("speak:synth" in getattr(clients.get(p), "allowed_types", ())
                                    for p in peers if isinstance(p, str)):
            return
        # the request the client will send: same session, so the same voice
        synth = Message("speak:synth", {"utterance": utterance}, message.context)
        utterance, _ = self.host.transform_dialogs(utterance, get_message_lang(synth))
        self.synth_ahead(utterance, self.host.plugins.tts._get_ctxt({"message": synth}))
