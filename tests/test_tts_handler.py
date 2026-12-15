"""``TTSHandler`` used on its own, with a small host, and through the protocol's delegates."""
import threading
from types import SimpleNamespace
from typing import Any, Dict, Tuple
from unittest.mock import MagicMock

from ovos_bus_client.message import Message

from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol
from hivemind_audio_binary_protocol.tts_handler import MAX_PENDING_PREFETCH, TTSHandler
from tests.test_tts_prefetch_small import (CountingTTS, Client, OTHER, PEER, SENTENCE, cache_dir,  # noqa: F401
                                           make_protocol, speak, synth, wait_for)


class Host:
    """The few things a ``TTSHandler`` asks of its protocol."""

    def __init__(self, tts: CountingTTS, client: Client) -> None:
        self.plugins = SimpleNamespace(tts=tts)
        self.hm_protocol = SimpleNamespace(clients={PEER: client})
        self.transformed: list = []

    def transform_dialogs(self, utterance: str, lang: str) -> Tuple[str, Dict[str, Any]]:
        return utterance, {}

    def transform_tts_audio(self, wav: str) -> str:
        self.transformed.append(wav)
        return wav


def test_prefetch_then_get_tts_runs_the_engine_once(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    host = Host(tts, Client())
    handler = TTSHandler(host)
    tts.gate.clear()
    handler.prefetch(speak())
    wait_for(lambda: tts.calls)  # running, held open
    answered = []
    asker = threading.Thread(target=lambda: answered.append(handler.get_tts(synth())))
    asker.start()
    asker.join(0.2)
    assert asker.is_alive()  # it waits for the running synthesis
    tts.gate.set()
    asker.join(10)
    assert tts.calls == [SENTENCE]
    assert host.transformed == answered
    wait_for(lambda: not handler.synths)


def test_prefetch_ignores_a_peer_that_cannot_ask_for_audio(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    handler = TTSHandler(Host(tts, Client(allowed=("recognizer_loop:b64_transcribe",))))
    handler.prefetch(speak())
    assert not handler.synths and not tts.calls


def test_prefetch_twice_queues_one_synthesis(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    handler = TTSHandler(Host(tts, Client()))
    handler.prefetch(speak())
    handler.prefetch(speak())
    wait_for(lambda: tts.calls)
    assert len(handler.synths) == 1
    tts.gate.set()
    wait_for(lambda: not handler.synths)
    assert tts.calls == [SENTENCE]


def test_queued_prefetch_is_cancelled_and_done_by_the_asker(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    handler = TTSHandler(Host(tts, Client()))
    handler.prefetch(speak())  # running, holds the one worker
    wait_for(lambda: tts.calls)
    handler.prefetch(speak(OTHER))  # queued behind it
    answered = []
    asker = threading.Thread(target=lambda: answered.append(handler.get_tts(synth(OTHER))))
    asker.start()
    wait_for(lambda: len(tts.calls) == 2)  # the asker ran it itself, not after the first
    tts.gate.set()
    asker.join(10)
    assert answered and tts.calls == [SENTENCE, OTHER]


def test_get_tts_without_prefetch_synthesises_directly(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    handler = TTSHandler(Host(tts, Client()))
    handler.get_tts(synth())
    assert tts.calls == [SENTENCE]
    assert not handler.synths


def test_protocol_delegates_to_its_handler(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    proto = make_protocol(tts, Client(), prefetch=False)
    assert isinstance(proto.tts_handler, TTSHandler)
    assert proto.tts_handler is proto.tts_handler
    assert proto._synths is proto.tts_handler.synths
    proto.handle_speak_prefetch(speak())
    wait_for(lambda: tts.calls)
    proto.get_tts(synth())
    assert tts.calls == [SENTENCE]


def test_prefetches_waiting_behind_a_slow_synthesis_are_bounded(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    handler = TTSHandler(Host(tts, Client()))
    for i in range(MAX_PENDING_PREFETCH + 4):
        handler.prefetch(speak(f"{SENTENCE} {i}"))
    wait_for(lambda: len(tts.calls) == 1)
    assert len(handler.synths) == MAX_PENDING_PREFETCH
    tts.gate.set()
    wait_for(lambda: not handler.synths)
