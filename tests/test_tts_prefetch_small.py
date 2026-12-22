"""TTS prefetch: a reply sentence is synthesised when the server forwards
``speak``, and the client's ``speak:synth`` joins that synthesis.

The TTS is a real ``ovos_plugin_manager`` TTS template whose ``get_tts``
counts calls and can be held open, so each test checks how many times the
engine ran.
"""
import os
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

from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol, PluginOptions

PEER = "Thalovant Mini AB12::mini-session"
SENTENCE = "Il est trois heures dix, Zoé Bérubé."
OTHER = "Il fera beau à Saint-Zoé-des-Neiges."
THIRD = "La porte du garage est fermée."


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


def test_a_request_goes_before_a_queued_prefetch_and_never_beside_a_running_one(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    client = Client()
    proto = make_protocol(tts, client)
    proto.agent_protocol.bus.emit(speak())  # runs, held open by the gate
    wait_for(lambda: tts.calls == [SENTENCE])
    proto.agent_protocol.bus.emit(speak(THIRD))  # queued behind it
    wait_for(lambda: len(proto.tts_handler.synths) == 2)
    asker = threading.Thread(target=proto.handle_speak_synth, args=(synth(OTHER),))
    asker.start()
    time.sleep(0.2)
    assert tts.calls == [SENTENCE], "a second call entered the engine"
    tts.gate.set()
    asker.join(10)
    assert len(client.sent) == 1
    wait_for(lambda: not proto.tts_handler.synths)
    assert tts.calls == [SENTENCE, OTHER, THIRD]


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


class SlowDialogTransformer:
    """A rewriter that takes as long as a call to a language model."""
    name = "slow-rewriter"
    priority = 50

    def __init__(self) -> None:
        self.calls: List[str] = []

    def transform(self, dialog: str, context: Optional[dict] = None) -> Tuple[str, dict]:
        self.calls.append(dialog)
        time.sleep(0.5)
        return dialog + " Voilà.", context or {}


def test_no_prefetch_while_a_dialog_transformer_is_loaded(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    proto = make_protocol(tts, Client())
    rewriter = SlowDialogTransformer()
    proto.dialog_transformers.loaded_plugins[rewriter.name] = rewriter
    start = time.monotonic()
    proto.agent_protocol.bus.emit(speak())
    assert time.monotonic() - start < 0.25, "the speak handler waited for the transformer"
    proto.handle_speak_synth(synth())
    assert rewriter.calls == [SENTENCE]
    assert tts.calls == [SENTENCE + " Voilà."]


def test_a_second_speak_keeps_the_running_prefetch(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    client = Client()
    proto = make_protocol(tts, client)
    proto.agent_protocol.bus.emit(speak())
    wait_for(lambda: tts.calls)
    running = dict(proto.tts_handler.synths)
    proto.agent_protocol.bus.emit(speak())
    assert proto.tts_handler.synths == running, "the second speak replaced the running synthesis"
    asker = threading.Thread(target=proto.handle_speak_synth, args=(synth(),))
    asker.start()
    time.sleep(0.2)
    assert tts.calls == [SENTENCE], "the request started a second synthesis beside the running one"
    tts.gate.set()
    asker.join(10)
    assert tts.calls == [SENTENCE]
    assert len(client.sent) == 1


def test_prefetch_when_destination_is_one_peer_string(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    proto = make_protocol(tts, Client())
    reply = speak()
    reply.context["destination"] = PEER  # the form Message.reply produces
    proto.agent_protocol.bus.emit(reply)
    wait_for(lambda: tts.calls == [SENTENCE])


def test_no_prefetch_with_the_tts_cache_off(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    tts.enable_cache = False
    client = Client()
    proto = make_protocol(tts, client)
    proto.agent_protocol.bus.emit(speak())
    time.sleep(0.2)  # a prefetch would have finished
    proto.handle_speak_synth(synth())
    assert tts.calls == [SENTENCE]
    assert len(client.sent) == 1


@pytest.mark.parametrize("second_listener", [False, True])
def test_a_queued_prefetch_runs_only_while_somebody_can_still_ask(cache_dir: str, second_listener: bool) -> None:
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    client, other = Client(), Client()
    proto = make_protocol(tts, client)
    proto.hm_protocol.clients["other::1"] = other
    proto.agent_protocol.bus.emit(speak())  # runs, held open by the gate
    wait_for(lambda: tts.calls)
    proto.agent_protocol.bus.emit(speak(OTHER))  # queued behind it
    if second_listener:
        reply = speak(OTHER)
        reply.context["destination"] = "other::1"
        proto.agent_protocol.bus.emit(reply)
    del proto.hm_protocol.clients[PEER]  # disconnected
    tts.gate.set()
    wait_for(lambda: not proto.tts_handler.synths)
    assert tts.calls == ([SENTENCE, OTHER] if second_listener else [SENTENCE])


def test_a_cached_sentence_does_not_wait_for_a_running_synthesis(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    client = Client()
    proto = make_protocol(tts, client)
    proto.handle_speak_synth(synth(OTHER))  # now cached
    tts.gate.clear()
    proto.agent_protocol.bus.emit(speak())  # runs, held open by the gate
    wait_for(lambda: tts.calls == [OTHER, SENTENCE])
    asker = threading.Thread(target=proto.handle_speak_synth, args=(synth(OTHER),), daemon=True)
    asker.start()
    asker.join(2)
    answered = not asker.is_alive()
    tts.gate.set()
    asker.join(10)
    assert answered, "cached audio waited for the engine"
    assert len(client.sent) == 2
    assert tts.calls == [OTHER, SENTENCE]


def test_a_cached_sentence_whose_file_is_gone_waits_for_the_engine(cache_dir: str) -> None:
    tts = CountingTTS(cache_dir)
    client = Client()
    proto = make_protocol(tts, client)
    proto.handle_speak_synth(synth(OTHER))
    os.remove(proto.get_tts(synth(OTHER)))  # evicted from disk
    tts.gate.clear()
    proto.agent_protocol.bus.emit(speak())
    wait_for(lambda: tts.calls == [OTHER, SENTENCE])
    asker = threading.Thread(target=proto.handle_speak_synth, args=(synth(OTHER),), daemon=True)
    asker.start()
    time.sleep(0.2)
    assert tts.calls == [OTHER, SENTENCE], "a second call entered the engine"
    tts.gate.set()
    asker.join(10)
    assert tts.calls == [OTHER, SENTENCE, OTHER]
    assert len(client.sent) == 2
