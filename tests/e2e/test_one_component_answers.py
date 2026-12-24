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
SPEC_ANSWERS = ["ovos.audio.speech", "ovos.mic.listen"]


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


def _finish():
    """Wait until the plugin ran every request, so a second answer is not missed."""
    _wait_for(lambda: "agent-requests" not in [t.name for t in threading.enumerate()])


def _listen(satellite, *types):
    heard = []
    for msg_type in types:
        satellite.internal_bus.on(msg_type, heard.append)
    return heard


def _received(satellite, *types):
    """The messages on the wire: the bus of a satellite gives them the other name too."""
    return [r.payload for r in satellite.recorder.snapshot()
            if r.direction == "in" and r.msg_type == "bus" and r.payload["type"] in types]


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
    _finish()

    assert [m.data["transcriptions"] for m in heard] == [[["hello world", 0.99]]]


def test_a_speech_request_has_one_utterance(audio_topology, ovos_services):
    _, master, satellite, _, _ = audio_topology

    satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
    _finish()

    assert _utterances(master) == [["hello world"]]


def test_a_synthesis_request_has_one_answer(audio_topology, ovos_services):
    _, _, satellite, _, _ = audio_topology
    heard = _listen(satellite, TTS_ANSWER)

    satellite.send(Message("speak:b64_audio", {"utterance": "hi", "lang": "en-us"}))
    _finish()

    answer, = heard
    assert base64.b64decode(answer.data["audio"]).startswith(b"RIFF")


@pytest.mark.parametrize("listen, answers", [(True, SPEC_ANSWERS), (False, SPEC_ANSWERS[:1])])
def test_a_request_with_the_specification_name_gets_that_name_back(
        audio_topology, ovos_services, listen, answers):
    _, _, satellite, _, _ = audio_topology

    satellite.send(Message("ovos.utterance.speak.b64", {"utterance": "hi", "listen": listen}))
    _finish()

    received = _received(satellite, *SPEC_ANSWERS, TTS_ANSWER)
    assert [m["type"] for m in received] == answers
    data = received[0]["data"]
    assert base64.b64decode(data.pop("audio")).startswith(b"RIFF")
    assert data == {"utterance": "hi", "listen": listen}


def test_a_failed_request_with_the_specification_name_gets_that_name_back(audio_topology):
    _, _, satellite, plugin, _ = audio_topology

    with mock.patch.object(plugin, "get_b64_tts", side_effect=RuntimeError("no audio")):
        satellite.send(Message("ovos.utterance.speak.b64", {"utterance": "hi", "listen": True}))
        _finish()

    assert [(m["type"], m["data"]["audio"]) for m in _received(
        satellite, *SPEC_ANSWERS, TTS_ANSWER)] == [("ovos.audio.speech", None)]


def test_what_the_user_says_does_not_wait_for_a_long_answer(audio_topology):
    _, master, satellite, plugin, _ = audio_topology
    go_on = threading.Event()

    with mock.patch.object(plugin, "get_b64_tts", side_effect=lambda m: go_on.wait(20) and "x"):
        for _ in range(3):
            satellite.send(Message("speak:b64_audio", {"utterance": "hi", "lang": "en-us"}))
        satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
        try:
            _wait_for(lambda: _utterances(master))
        finally:
            go_on.set()
            _finish()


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


def test_a_long_answer_loses_no_sentence(audio_topology):
    """Each sentence is one request, and a satellite drops the ones that fail."""
    _, _, satellite, plugin, _ = audio_topology
    go_on = threading.Event()
    heard = _listen(satellite, TTS_ANSWER)
    sentences = [f"sentence {i}" for i in range(40)]

    with mock.patch.object(plugin, "get_b64_tts", side_effect=lambda m: go_on.wait(20) and "x"):
        for sentence in sentences:
            satellite.send(Message("speak:b64_audio", {"utterance": sentence, "lang": "en-us"}))
        go_on.set()
        _wait_for(lambda: len(heard) == len(sentences))

    assert [(m.data["utterance"], m.data["audio"]) for m in heard] == [(s, "x") for s in sentences]


def test_a_client_whose_requests_need_too_much_memory_is_told(audio_topology):
    _, _, satellite, plugin, stt = audio_topology
    blocked = _Blocked(stt)
    speaking, go_on = threading.Event(), threading.Event()
    heard = _listen(satellite, STT_ANSWER, UNKNOWN, "speak:synth.error", TTS_ANSWER)

    def synthesize(message):
        speaking.set()
        assert go_on.wait(20)
        return "x"

    with mock.patch("hivemind_audio_binary_protocol.agent_requests.MAX_WAITING_BYTES", 10), \
            mock.patch.object(plugin, "get_b64_tts", side_effect=synthesize):
        satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
        satellite.send(Message("speak:b64_audio", {"utterance": "hi"}))
        assert blocked.started.wait(10) and speaking.wait(10)
        # nothing waits yet, so a request over the limit is taken
        satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
        satellite.send(Message("speak:b64_audio", {"utterance": "hi"}))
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
        go_on.set()
        _wait_for(lambda: len(heard) == 4 + 4)


def test_a_client_that_left_needs_no_speech(audio_topology):
    _, _, satellite, plugin, _ = audio_topology
    speaking, go_on = threading.Event(), threading.Event()
    spoken = []

    def synthesize(message):
        spoken.append(message.data["utterance"])
        speaking.set()
        assert go_on.wait(20)
        return "x"

    with mock.patch.object(plugin, "get_b64_tts", side_effect=synthesize):
        satellite.send(Message("speak:b64_audio", {"utterance": "one"}))
        assert speaking.wait(10)
        satellite.send(Message("speak:b64_audio", {"utterance": "two"}))
        satellite.disconnect()
        go_on.set()
        _finish()

    assert spoken == ["one"]


def test_the_utterance_goes_to_the_bus_of_the_client(audio_topology):
    """An agent can have one bus for each client."""
    _, master, satellite, _, _ = audio_topology
    bus = mock.Mock()
    connection = master.hm_protocol.clients[satellite.peer]

    with mock.patch.object(master.agent_protocol, "get_bus", return_value=bus) as get_bus:
        satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
        _finish()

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
        _finish()

    assert [m.data for m in heard] == [{"error": "backend_unavailable"}]


@pytest.mark.parametrize("request_type, data", [
    ("recognizer_loop:b64_transcribe", AUDIO), ("recognizer_loop:b64_audio", {"audio": "a"}),
    ("speak:b64_audio", {"utterance": "hi"}), ("speak:synth", {"utterance": "hi"})])
def test_answers_stay_with_the_connection_that_asked(audio_topology, request_type, data):
    """The next connection can have the same peer name."""
    _, master, satellite, plugin, stt = audio_topology
    blocked = _Blocked(stt)
    speaking = threading.Event()

    def synthesize(message):
        speaking.set()
        assert blocked.go_on.wait(20)
        raise RuntimeError("no audio")

    with mock.patch.object(plugin, "get_tts", side_effect=synthesize):
        satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
        satellite.send(Message("speak:b64_audio", {"utterance": "hi"}))
        assert blocked.started.wait(10) and speaking.wait(10)
        satellite.send(Message(request_type, data))
        first = master.hm_protocol.clients[satellite.peer]
        second = mock.Mock(peer=satellite.peer)
        with mock.patch.dict(master.hm_protocol.clients, {satellite.peer: second}), \
                mock.patch.object(first, "send") as send:
            blocked.go_on.set()
            _finish()

    second.send.assert_not_called()
    send.assert_not_called()


def _speech_after_a_disconnect(topology, bus, api_key):
    """The utterances on ``bus``, for a client that left while its speech ran and waited."""
    _, master, satellite, _, stt = topology
    blocked = _Blocked(stt)
    connection = master.hm_protocol.clients[satellite.peer]
    satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
    assert blocked.started.wait(10)
    satellite.send(Message("recognizer_loop:b64_audio", AUDIO))
    satellite.disconnect()

    with mock.patch.object(master.agent_protocol, "get_bus", return_value=bus) as get_bus, \
            mock.patch.object(connection, "resolve_user",
                              return_value=mock.Mock(api_key=api_key or connection.key)):
        blocked.go_on.set()
        _finish()

    assert all(c.args == (connection,) for c in get_bus.call_args_list)
    assert _utterances(master) == []  # the shared bus
    return [c.args[0].data["utterances"] for c in bus.emit.call_args_list
            if c.args[0].msg_type == UTTERANCE]


def test_speech_of_a_client_that_left_goes_to_the_bus_of_that_client(audio_topology):
    assert _speech_after_a_disconnect(audio_topology, mock.Mock(), None) == [["hello world"]] * 2


def test_speech_of_a_revoked_client_is_no_command(audio_topology):
    assert _speech_after_a_disconnect(audio_topology, mock.Mock(), "revoked") == []


def test_a_plugin_that_exits_does_not_end_the_queue(audio_topology):
    _, _, satellite, plugin, _ = audio_topology
    heard = _listen(satellite, TTS_ANSWER)

    with mock.patch.object(plugin, "get_b64_tts", side_effect=[SystemExit(1), "x"]):
        satellite.send(Message("speak:b64_audio", {"utterance": "one"}))
        satellite.send(Message("speak:b64_audio", {"utterance": "two"}))
        _wait_for(lambda: heard)

    assert [m.data["utterance"] for m in heard] == ["two"]


def test_the_plugin_still_answers_on_the_agent_bus(audio_topology):
    """A hivemind-core that does not offer messages emits them there."""
    _, master, satellite, plugin, _ = audio_topology
    heard = _listen(satellite, STT_ANSWER)

    with mock.patch.object(plugin, "handle_agent_message", return_value=False):
        satellite.send(Message("recognizer_loop:b64_transcribe", AUDIO))
    _wait_for(lambda: heard)

    assert len(heard) == 1
