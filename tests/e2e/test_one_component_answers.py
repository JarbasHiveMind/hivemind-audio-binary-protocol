"""A satellite gets one answer when an OVOS service shares the agent bus (HiveMind-core#513).

``ovos_services`` stands in for ovos-dinkum-listener and ovos-audio: it
subscribes to the same requests on the agent bus and answers them too.
"""
import base64
import threading
import time
from unittest import mock

import pytest
from hivescope.node import SatelliteNode
from ovos_bus_client.message import Message

from tests.e2e.conftest import make_pcm_bytes

AUDIO = {"audio": base64.b64encode(make_pcm_bytes(1600)).decode("utf-8"), "lang": "en-us"}
UNKNOWN = "recognizer_loop:speech.recognition.unknown"
UTTERANCE = "recognizer_loop:utterance"
STT_ANSWER = "recognizer_loop:b64_transcribe.response"
TTS_ANSWER = "speak:b64_audio.response"


@pytest.fixture
def ovos_services(audio_topology):
    _, master, _, _, _ = audio_topology
    bus = master.agent_protocol.bus
    bus.on("recognizer_loop:b64_transcribe", lambda m: bus.emit(
        m.reply(STT_ANSWER, {"transcriptions": [("from ovos", 1.0)], "lang": "en-us"})))
    bus.on("recognizer_loop:b64_audio", lambda m: bus.emit(
        m.forward(UTTERANCE, {"utterances": ["from ovos"], "lang": "en-us"})))
    bus.on("speak:b64_audio", lambda m: bus.emit(m.reply(TTS_ANSWER, {"audio": "from ovos"})))


def _wait_for(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.01)
    assert condition()


def _finish(satellite):
    """Wait until the plugin ran every request, so a second answer is not missed."""
    satellite.send(Message("speak:synth", {"utterance": "last", "lang": "en-us"}))
    _wait_for(lambda: [r for r in satellite.recorder.snapshot()
                       if r.direction == "in" and r.msg_type == "bin"])


def _listen(satellite, *types):
    heard = []
    for msg_type in types:
        satellite.internal_bus.on(msg_type, heard.append)
    return heard


def _utterances(master):
    return [m.data["utterances"] for m in master.agent_protocol.injected
            if m.msg_type == UTTERANCE]


class _Blocked:
    """An STT call that waits until the test lets it go on."""

    def __init__(self, stt):
        self.started, self.go_on = threading.Event(), threading.Event()
        self._transcribe, stt.transcribe = stt.transcribe, self

    def __call__(self, audio, lang=None):
        self.started.set()
        assert self.go_on.wait(10)
        return self._transcribe(audio, lang)


def test_a_transcription_request_has_one_answer(audio_topology, ovos_services):
    _, _, satellite, _, _ = audio_topology
    heard = _listen(satellite, STT_ANSWER)

    satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    _finish(satellite)

    assert [m.data["transcriptions"] for m in heard] == [[["hello world", 0.99]]]


def test_a_speech_request_has_one_utterance(audio_topology, ovos_services):
    _, master, satellite, _, _ = audio_topology

    satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
    _finish(satellite)

    assert _utterances(master) == [["hello world"]]


def test_a_synthesis_request_has_one_answer(audio_topology, ovos_services):
    _, _, satellite, _, _ = audio_topology
    heard = _listen(satellite, TTS_ANSWER)

    satellite.send(Message("speak:b64_audio", {"utterance": "hi", "lang": "en-us"}))
    _finish(satellite)

    answer, = heard
    assert base64.b64decode(answer.data["audio"]).startswith(b"RIFF")


def test_the_requests_of_one_client_keep_their_order(audio_topology):
    _, _, satellite, _, stt = audio_topology
    blocked = _Blocked(stt)
    heard = _listen(satellite, STT_ANSWER, TTS_ANSWER)

    satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    assert blocked.started.wait(10)
    satellite.send(Message("speak:b64_audio", {"utterance": "hi", "lang": "en-us"}))
    assert heard == []
    blocked.go_on.set()
    _wait_for(lambda: len(heard) == 2)

    assert [m.msg_type for m in heard] == [STT_ANSWER, TTS_ANSWER]


def test_a_slow_request_holds_up_no_other_client(audio_topology):
    _, master, satellite, _, stt = audio_topology
    blocked = _Blocked(stt)
    other = SatelliteNode.create("other")
    other.connect(master, allowed_types=["speak:b64_audio"])
    heard = _listen(other, TTS_ANSWER)
    try:
        satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
        assert blocked.started.wait(10)
        other.send(Message("speak:b64_audio", {"utterance": "hi", "lang": "en-us"}))

        _wait_for(lambda: heard)
    finally:
        blocked.go_on.set()
        other.disconnect()
        other.cleanup()


def test_a_client_that_sends_too_many_requests_is_told(audio_topology):
    from hivemind_audio_binary_protocol.agent_requests import MAX_WAITING_REQUESTS
    _, _, satellite, _, stt = audio_topology
    blocked = _Blocked(stt)
    heard = _listen(satellite, STT_ANSWER, UNKNOWN, "speak:synth.error", TTS_ANSWER)
    satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    assert blocked.started.wait(10)
    for _ in range(MAX_WAITING_REQUESTS):
        satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    assert heard == []

    satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
    satellite.send(Message("speak:synth", {"utterance": "hi"}))
    satellite.send(Message("speak:b64_audio", {"utterance": "hi"}))

    assert [(m.msg_type, m.data) for m in heard] == [
        (STT_ANSWER, {"lang": "en-us", "transcriptions": [], "error": "stt_failed"}),
        (UNKNOWN, {"error": "stt_failed"}),
        ("speak:synth.error", {"utterance": "hi"}),
        (TTS_ANSWER, {"utterance": "hi", "audio": None})]
    blocked.go_on.set()
    _wait_for(lambda: len(heard) == 4 + 1 + MAX_WAITING_REQUESTS)


def test_the_utterance_goes_to_the_bus_of_the_client(audio_topology):
    """An agent can have one bus for each client."""
    _, master, satellite, _, _ = audio_topology
    bus = mock.Mock()
    connection = master.hm_protocol.clients[satellite.peer]

    with mock.patch.object(master.agent_protocol, "get_bus", return_value=bus) as get_bus:
        satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
        _finish(satellite)

    get_bus.assert_called_with(connection)
    (utterance,), _ = bus.emit.call_args
    assert utterance.data["utterances"] == ["hello world"]
    assert _utterances(master) == []


def test_speech_while_the_agent_bus_is_down_is_answered(audio_topology):
    _, master, satellite, _, _ = audio_topology
    heard = _listen(satellite, UNKNOWN)

    with mock.patch.object(master.agent_protocol, "get_bus",
                           side_effect=ConnectionError("no OVOS messagebus")):
        satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
        _finish(satellite)

    assert [m.data for m in heard] == [{"error": "backend_unavailable"}]


def test_the_plugin_still_answers_on_the_agent_bus(audio_topology):
    """A hivemind-core that does not offer messages emits them there."""
    _, master, satellite, plugin, _ = audio_topology
    heard = _listen(satellite, STT_ANSWER)

    with mock.patch.object(plugin, "handle_agent_message", return_value=False):
        satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    _wait_for(lambda: heard)

    assert len(heard) == 1
