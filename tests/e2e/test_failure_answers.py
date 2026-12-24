"""Every audio request of a satellite is answered, also when there is no result.

The requests go through the real ``handle_message`` of hivemind-core. The
answer shapes are the ones of the Wyoming binary protocol.
"""
import base64
import time

import pytest

from hivemind_bus_client.message import HiveMessage, HiveMessageType, HiveMindBinaryPayloadType
from ovos_bus_client.message import Message

from tests.e2e.conftest import StubWakeWord, make_pcm_bytes

PCM = make_pcm_bytes(1600)
B64 = base64.b64encode(PCM).decode("utf-8")
UNKNOWN = "recognizer_loop:speech.recognition.unknown"
TRANSCRIBE = "recognizer_loop:transcribe.response"
B64_TRANSCRIBE = "recognizer_loop:b64_transcribe.response"
UNSUPPORTED = {"error": "unsupported_audio_format", "sample_rate": 16000, "sample_width": 2}
# how the engine reports that it heard nothing
NO_WORDS = [[], [("", 1.0)], [(None, 0.0)], [(" '\" ", 1.0)]]


def _set_stt(stt, result):
    """Make the stub engine answer ``result``, or raise it; record the language."""
    stt.langs = []

    def transcribe(audio, lang=None):
        stt.langs.append(lang)
        if isinstance(result, Exception):
            raise result
        return result

    stt.transcribe = transcribe


def _listen(satellite, *types):
    heard = []
    for msg_type in types:
        satellite.internal_bus.on(msg_type, heard.append)
    return heard


def _wait(heard, seconds=5.0):
    """The answers, after the first one and a moment for any further one."""
    end = time.monotonic() + seconds
    while not heard and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(0.2)
    return [(m.msg_type, m.data) for m in heard]


def _utterances(master):
    return master.agent_protocol.last_injected("recognizer_loop:utterance")


def _binary(satellite, bin_type, **metadata):
    metadata = {"sample_rate": 16000, "sample_width": 2, **metadata}
    satellite.send(HiveMessage(HiveMessageType.BINARY, payload=PCM,
                               bin_type=bin_type, metadata=metadata))


ANSWERS = ["result", "no-words", "empty-text", "none-text", "quotes-only", "raises"]
RESULTS = dict(zip(ANSWERS[1:], NO_WORDS + [ConnectionError("503")]))


@pytest.mark.parametrize("case", RESULTS)
def test_binary_transcribe_is_answered(audio_topology, case):
    _, _, satellite, _, stt = audio_topology
    _set_stt(stt, RESULTS[case])
    heard = _listen(satellite, TRANSCRIBE, UNKNOWN)

    _binary(satellite, HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE, lang="pt-pt")

    data = {"transcriptions": [], "lang": "pt-pt"}
    if case == "raises":
        data["error"] = "stt_failed"
    assert _wait(heard) == [(TRANSCRIBE, data)]


@pytest.mark.parametrize("case", RESULTS)
def test_binary_handle_injects_nothing_without_words(audio_topology, case):
    _, master, satellite, _, stt = audio_topology
    _set_stt(stt, RESULTS[case])
    heard = _listen(satellite, UNKNOWN)

    _binary(satellite, HiveMindBinaryPayloadType.STT_AUDIO_HANDLE, lang="en-us")

    assert _wait(heard) == [(UNKNOWN, {"error": "stt_failed"} if case == "raises" else {})]
    assert _utterances(master) is None


@pytest.mark.parametrize("case", RESULTS)
def test_b64_audio_is_answered_and_injects_nothing(audio_topology, case):
    _, master, satellite, _, stt = audio_topology
    _set_stt(stt, RESULTS[case])
    heard = _listen(satellite, UNKNOWN)

    satellite.send(Message("recognizer_loop:b64_audio", {"audio": B64, "lang": "en-us"}))

    assert _wait(heard) == [(UNKNOWN, {"error": "stt_failed"} if case == "raises" else {})]
    assert _utterances(master) is None


@pytest.mark.parametrize("case", RESULTS)
def test_b64_transcribe_is_answered(audio_topology, case):
    _, _, satellite, _, stt = audio_topology
    _set_stt(stt, RESULTS[case])
    heard = _listen(satellite, B64_TRANSCRIBE)

    satellite.send(Message("recognizer_loop:b64_transcribe", {"audio": B64, "lang": "pt-pt"}))

    data = {"lang": "pt-PT", "transcriptions": []}
    if case == "raises":
        data["error"] = "stt_failed"
    assert _wait(heard) == [(B64_TRANSCRIBE, data)]


@pytest.mark.parametrize("data", [{"audio": "aGVsbG8"}, {}], ids=["bad-base64", "no-audio"])
def test_a_b64_request_that_cannot_be_read_injects_nothing(audio_topology, data):
    _, master, satellite, _, _ = audio_topology
    heard = _listen(satellite, UNKNOWN)

    satellite.send(Message("recognizer_loop:b64_audio", data))

    assert _wait(heard) == [(UNKNOWN, {"error": "stt_failed"})]
    assert _utterances(master) is None


@pytest.mark.parametrize("wrong", [{"sample_rate": 1}, {"sample_rate": "48000"}, {"sample_rate": None}, {"sample_width": 5}],
                         ids=str)
def test_b64_audio_in_an_unsupported_format(audio_topology, wrong):
    _, master, satellite, _, stt = audio_topology
    heard = _listen(satellite, UNKNOWN)

    satellite.send(Message("recognizer_loop:b64_audio", {"audio": B64, **wrong}))

    assert _wait(heard) == [(UNKNOWN, UNSUPPORTED)]
    assert _utterances(master) is None
    assert stt.transcribed == []


def test_b64_transcribe_in_an_unsupported_format(audio_topology):
    _, _, satellite, _, stt = audio_topology
    heard = _listen(satellite, UNKNOWN, B64_TRANSCRIBE)

    satellite.send(Message("recognizer_loop:b64_transcribe",
                           {"audio": B64, "sample_rate": 1, "lang": "en-us"}))

    assert _wait(heard) == [(B64_TRANSCRIBE, {"lang": "en-US", "transcriptions": [], **UNSUPPORTED})]
    assert stt.transcribed == []


def _break_tts(protocol):
    def get_tts(sentence, wav_file, lang=None, voice=None):
        raise ConnectionError("503")

    protocol.plugins.tts.get_tts = get_tts


def test_speak_synth_failure_is_answered(audio_topology):
    _, _, satellite, protocol, _ = audio_topology
    _break_tts(protocol)
    heard = _listen(satellite, "speak:synth.error")

    satellite.send(Message("speak:synth", {"utterance": "a sentence that fails"}))

    assert _wait(heard) == [("speak:synth.error", {"utterance": "a sentence that fails"})]


def test_speak_b64_failure_is_answered(audio_topology):
    _, _, satellite, protocol, _ = audio_topology
    _break_tts(protocol)
    heard = _listen(satellite, "speak:b64_audio.response")
    data = {"utterance": "another sentence that fails", "listen": True}

    satellite.send(Message("speak:b64_audio", data))

    assert _wait(heard) == [("speak:b64_audio.response", {**data, "audio": None})]


def test_speak_synth_uses_the_language_of_the_message(audio_topology):
    _, _, satellite, protocol, _ = audio_topology
    langs = []
    real = protocol.plugins.tts.get_tts

    def get_tts(sentence, wav_file, lang=None, voice=None):
        langs.append(lang)
        return real(sentence, wav_file, lang=lang, voice=voice)

    protocol.plugins.tts.get_tts = get_tts
    protocol.plugins.tts.enable_cache = False

    satellite.send(Message("speak:synth", {"utterance": "bom dia", "lang": "pt-pt"}))
    end = time.monotonic() + 5
    while not langs and time.monotonic() < end:
        time.sleep(0.02)

    assert [lang.lower() for lang in langs] == ["pt-pt"]


def _deployment_in_portuguese(master, protocol):
    """The STT of the server is set to pt-PT, and the client declares en-US."""
    protocol.plugins.stt.lang = "pt-PT"
    (client,) = master.hm_protocol.clients.values()
    client.sess.lang = "en-US"


def _request(satellite, path, lang):
    lang = {"lang": lang} if lang else {}
    if path == "transcribe":
        _binary(satellite, HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE, **lang)
    elif path == "handle":
        _binary(satellite, HiveMindBinaryPayloadType.STT_AUDIO_HANDLE, **lang)
    else:
        satellite.send(Message(f"recognizer_loop:{path}", {"audio": B64, **lang}))


PATHS = ["transcribe", "handle", "b64_transcribe", "b64_audio"]
LANGUAGES = {  # asked, detected, expected
    "default": (None, None, "pt-PT"),
    "request-wins": ("es-ES", "fr-FR", "es-ES"),
    "detected": (None, "fr-FR", "fr-FR"),
}


@pytest.mark.parametrize("case", LANGUAGES)
@pytest.mark.parametrize("path", PATHS)
def test_the_stt_language(audio_topology, path, case):
    _, master, satellite, protocol, stt = audio_topology
    asked, detected, expected = LANGUAGES[case]
    _deployment_in_portuguese(master, protocol)
    if detected:
        protocol.transform_audio = lambda audio: (audio, {"stt_lang": detected})
    _set_stt(stt, [("hello", 1.0)])
    heard = _listen(satellite, TRANSCRIBE, B64_TRANSCRIBE)

    _request(satellite, path, asked)
    end = time.monotonic() + 5
    while time.monotonic() < end and not (heard or _utterances(master)):
        time.sleep(0.02)

    answer = heard[0] if heard else _utterances(master)
    assert answer.data["lang"] == expected
    assert stt.langs == [expected]


@pytest.mark.parametrize("detected", [None, "fr-FR"])
@pytest.mark.parametrize("path", ["transcribe", "b64_transcribe"])
def test_a_failed_transcription_names_the_language_it_used(audio_topology, path, detected):
    _, master, satellite, protocol, stt = audio_topology
    _deployment_in_portuguese(master, protocol)
    if detected:
        protocol.transform_audio = lambda audio: (audio, {"stt_lang": detected})
    _set_stt(stt, ConnectionError("503"))
    heard = _listen(satellite, TRANSCRIBE, B64_TRANSCRIBE)

    _request(satellite, path, None)

    ((_, data),) = _wait(heard)
    assert data["lang"] == (detected or "pt-PT")


@pytest.mark.parametrize("synth", [True, False], ids=["speak:synth", "speak:b64_audio"])
def test_an_empty_tts_file_is_a_failure(audio_topology, synth):
    _, _, satellite, protocol, _ = audio_topology

    def get_tts(sentence, wav_file, lang=None, voice=None):
        open(wav_file, "wb").close()
        return wav_file, None

    protocol.plugins.tts.get_tts = get_tts
    protocol.plugins.tts.enable_cache = False
    heard = _listen(satellite, "speak:synth.error", "speak:b64_audio.response")
    data = {"utterance": "nothing comes out"}

    satellite.send(Message("speak:synth" if synth else "speak:b64_audio", data))

    expected = ("speak:synth.error", data) if synth else \
        ("speak:b64_audio.response", {**data, "audio": None})
    assert _wait(heard) == [expected]


@pytest.mark.parametrize("result", [[("hello", 1.0)], [("", 1.0)], ConnectionError("503")],
                         ids=["words", "no-words", "raises"])
def test_microphone_stream(audio_topology, monkeypatch, result):
    _, master, satellite, _, stt = audio_topology
    _set_stt(stt, result)
    wake = iter([True])
    monkeypatch.setattr(StubWakeWord, "found_wake_word", lambda self, *a: next(wake, False))
    monkeypatch.setattr(StubWakeWord, "update", lambda self, chunk: None, raising=False)
    heard = _listen(satellite, UNKNOWN, "recognizer_loop:utterance")
    _deployment_in_portuguese(master, audio_topology[3])

    satellite.send(HiveMessage(HiveMessageType.BINARY, payload=PCM,
                               bin_type=HiveMindBinaryPayloadType.RAW_AUDIO,
                               metadata={"sample_rate": 16000, "sample_width": 2}))
    answers = _wait(heard, seconds=10)

    assert stt.langs == ["pt-PT"]
    if result == [("hello", 1.0)]:
        assert answers == [("recognizer_loop:utterance", {"utterances": ["hello"], "lang": "pt-PT"})]
        assert _utterances(master).data["lang"] == "pt-PT"
    else:
        error = {"error": "stt_failed"} if isinstance(result, Exception) else {}
        assert answers == [(UNKNOWN, error)]
        assert _utterances(master) is None
