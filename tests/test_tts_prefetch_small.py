"""TTS prefetch: a reply sentence is synthesised when the hub forwards
``speak``, and the client's ``speak:synth`` joins that synthesis.

The TTS is a real ``ovos_plugin_manager`` TTS template whose ``get_tts``
counts calls and can be held open, so each test checks how many times the
engine ran.
"""
import tempfile
import threading
import time
from typing import Callable, List, Optional, Tuple
from unittest.mock import MagicMock

import pytest
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session
from ovos_plugin_manager.templates.tts import TTS, TTSContext
from ovos_utils.fakebus import FakeBus

from hivemind_audio_binary_protocol import protocol
from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol, PluginOptions

PEER = "Thalovant Mini AB12::mini-session"
SENTENCE = "Il est trois heures dix, Zoé Bérubé."
OTHER = "Il fera beau à Saint-Zoé-des-Neiges."


class CountingTTS(TTS):
    """Writes a WAV per call; ``gate`` holds calls open until set."""

    def __init__(self, cache_dir: str, fail_calls: Tuple[int, ...] = ()) -> None:
        super().__init__(config={"preloaded_cache": cache_dir})
        self.calls: List[str] = []
        self.gate = threading.Event()
        self.gate.set()
        self.fail_calls = fail_calls

    @property
    def plugin_id(self) -> str:
        return "counting-tts"

    def get_tts(self, sentence: str, wav_file: str, lang: Optional[str] = None,
                voice: Optional[str] = None) -> Tuple[str, None]:
        self.calls.append(sentence)
        assert self.gate.wait(10), "test gate never opened"
        if len(self.calls) in self.fail_calls:
            raise RuntimeError("phoonnx answered 500")
        with open(wav_file, "wb") as f:
            f.write(b"RIFF" + sentence.encode("utf-8"))
        return wav_file, None


class Client:
    """The parts of a HiveMindClientConnection the protocol reads."""

    def __init__(self, allowed: Tuple[str, ...] = ("speak:synth",)) -> None:
        self.peer = PEER
        self.allowed_types = list(allowed)
        self.sess = Session(session_id="mini-session", lang="fr-FR")
        self.sent: list = []

    def send(self, message) -> None:
        self.sent.append(message)


@pytest.fixture
def cache_dir(tmp_path, monkeypatch) -> str:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(TTSContext, "_caches", {})
    return str(tmp_path / "tts-cache")


def make_protocol(tts: TTS, client: Client, prefetch: bool = True) -> AudioBinaryProtocol:
    """A protocol on a fake agent bus, with one connected client."""
    proto = AudioBinaryProtocol(
        agent_protocol=MagicMock(bus=FakeBus()),
        plugins=PluginOptions(wakeword="dummy", tts=tts, stt=MagicMock(), vad=MagicMock()),
        config={"hotwords": {"dummy": {"module": "stub"}}, "tts_prefetch": prefetch},
    )
    proto.hm_protocol = MagicMock()
    proto.hm_protocol.clients = {PEER: client}
    return proto


def speak(sentence: str = SENTENCE) -> Message:
    """A skill's reply, addressed back to the asking peer."""
    return Message("speak", {"utterance": sentence},
                   {"destination": [PEER], "source": "skills",
                    "session": {"session_id": "mini-session", "lang": "fr-FR"}})


def synth(sentence: str = SENTENCE) -> Message:
    """The board's request for the audio of that reply."""
    return Message("speak:synth", {"utterance": sentence, "lang": "fr-FR"},
                   {"source": PEER, "destination": "audio",
                    "session": {"session_id": "mini-session", "lang": "fr-FR"}})


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def test_speak_synth_joins_the_prefetch(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    client = Client()
    proto = make_protocol(tts, client)
    proto.agent_protocol.bus.emit(speak())
    wait_for(lambda: tts.calls)
    asker = threading.Thread(target=proto.handle_speak_synth, args=(synth(),))
    asker.start()
    time.sleep(0.1)
    assert not client.sent  # still waiting on the running synthesis
    tts.gate.set()
    asker.join(10)
    assert tts.calls == [SENTENCE]
    assert len(client.sent) == 1
    wait_for(lambda: not proto.tts_handler.synths)  # the finished future removes itself


def test_failed_synthesis_falls_back_to_a_direct_call(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir, fail_calls=(1,))
    tts.gate.clear()
    client = Client()
    proto = make_protocol(tts, client)
    proto.agent_protocol.bus.emit(speak())
    wait_for(lambda: tts.calls)
    asker = threading.Thread(target=proto.handle_speak_synth, args=(synth(),))
    asker.start()
    time.sleep(0.1)  # the request joins the running synthesis, which then fails
    tts.gate.set()
    asker.join(10)
    assert tts.calls == [SENTENCE, SENTENCE]
    assert len(client.sent) == 1


def test_a_request_never_waits_behind_another_sentences_prefetch(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    client = Client()
    proto = make_protocol(tts, client)
    proto.agent_protocol.bus.emit(speak())  # runs, held open by the gate
    wait_for(lambda: tts.calls == [SENTENCE])
    proto.agent_protocol.bus.emit(speak(OTHER))  # queued behind it
    wait_for(lambda: len(proto.tts_handler.synths) == 2)
    asker = threading.Thread(target=proto.handle_speak_synth, args=(synth(OTHER),))
    asker.start()
    # the queued prefetch is cancelled and the request synthesises at once
    wait_for(lambda: tts.calls == [SENTENCE, OTHER])
    assert len(proto.tts_handler.synths) == 1
    tts.gate.set()
    asker.join(10)
    assert len(client.sent) == 1
    wait_for(lambda: not proto.tts_handler.synths)
    assert tts.calls == [SENTENCE, OTHER]  # the cancelled prefetch never ran


def test_the_prefetches_waiting_behind_a_slow_synthesis_are_bounded(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    tts.gate.clear()  # the synthesis in the one worker is slow
    client = Client()
    proto = make_protocol(tts, client)
    limit = protocol.MAX_PENDING_PREFETCH
    sentences = [f"{SENTENCE} {i}" for i in range(limit + 4)]
    for sentence in sentences:
        proto.agent_protocol.bus.emit(speak(sentence))
    wait_for(lambda: len(tts.calls) == 1)
    time.sleep(0.2)
    assert len(proto.tts_handler.synths) == limit, "the queue of prefetches is not bounded"

    skipped = sentences[-1]  # no prefetch for it: speak:synth still synthesises it on its own
    tts.gate.set()
    proto.handle_speak_synth(synth(skipped))
    assert len(client.sent) == 1 and skipped in tts.calls


def test_no_prefetch_for_a_client_not_allowed_speak_synth(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    proto = make_protocol(tts, Client(allowed=("recognizer_loop:utterance",)))
    proto.agent_protocol.bus.emit(speak())
    time.sleep(0.1)
    assert tts.calls == []


def test_prefetch_is_off_unless_switched_on(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    client = Client()
    proto = make_protocol(tts, client, prefetch=False)
    proto.agent_protocol.bus.emit(speak())
    time.sleep(0.1)
    assert tts.calls == []
    proto.handle_speak_synth(synth())  # still answered, as on dev
    assert tts.calls == [SENTENCE]
    assert len(client.sent) == 1
