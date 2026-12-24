"""Two satellites send speech at other sample rates and widths than 16 kHz and 16 bits.

The speech is a tone, and the stub engine reads its input as 16 kHz 16-bit samples and
answers with the pitch that it hears. Audio that is not converted has another pitch.
"""
import base64
import math
import struct
import time

import pytest
from hivemind_bus_client.message import HiveMessage, HiveMessageType, HiveMindBinaryPayloadType
from hivescope import Link, TopologyBuilder
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session

import hivemind_audio_binary_protocol.protocol as protocol_module
from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol, PluginOptions
from tests.e2e.conftest import StubSTT, StubTTS, StubVAD, StubWakeWord

UTTERANCE = "recognizer_loop:utterance"
B64 = {"b64_transcribe": "recognizer_loop:b64_transcribe", "b64_audio": "recognizer_loop:b64_audio"}
BINARY = {"transcribe": HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE,
          "handle": HiveMindBinaryPayloadType.STT_AUDIO_HANDLE,
          "microphone": HiveMindBinaryPayloadType.RAW_AUDIO}


def tone(hertz, rate, width, seconds=0.5):
    """A tone at half of full scale as little-endian PCM. Samples of 8 bits are unsigned."""
    peak = 1 << (8 * width - 2)
    samples = (round(peak * math.sin(2 * math.pi * hertz * n / rate)) for n in range(int(rate * seconds)))
    if width == 1:
        return bytes(sample + 128 for sample in samples)
    return b"".join(sample.to_bytes(width, "little", signed=True) for sample in samples)


class PitchSTT(StubSTT):
    def transcribe(self, audio, lang=None):
        samples = struct.unpack(f"<{len(audio.frame_data) // 2}h", audio.frame_data)
        periods = sum(a < 0 <= b for a, b in zip(samples, samples[1:]))
        return [(f"{round(periods * 16000 / len(samples), -1):.0f} hertz", 1.0)]


class OneWakeWord(StubWakeWord):
    """Hears the wake word in the first chunk."""

    def __init__(self):
        super().__init__()
        self.heard = iter([True])

    def update(self, chunk):
        pass

    def found_wake_word(self, frame_data=None):
        return next(self.heard, False)


@pytest.fixture
def mesh(monkeypatch):
    """A server and two satellites, each on a link."""
    monkeypatch.setattr(protocol_module.OVOSWakeWordFactory, "create_hotword",
                        staticmethod(lambda *args, **kwargs: OneWakeWord()))
    monkeypatch.setattr(AudioBinaryProtocol, "listeners", {})
    monkeypatch.setattr(AudioBinaryProtocol, "refused_streams", set())
    topology = TopologyBuilder()
    master = topology.add_master("M0")
    satellites = [topology.add_satellite(name, master, link=Link(), allowed_types=[UTTERANCE, *B64.values()])
                  for name in ("S0", "S1")]
    plugin = AudioBinaryProtocol(
        agent_protocol=master.agent_protocol, config={"hotwords": {"dummy": {"module": "stub"}}},
        plugins=PluginOptions(wakeword="dummy", tts=StubTTS(), stt=PitchSTT(), vad=StubVAD()))
    plugin.hm_protocol = master.hm_protocol
    master.hm_protocol.binary_data_protocol = plugin
    topology.start_all()
    utterances = []
    master.agent_protocol.bus.on(UTTERANCE, utterances.append)
    yield satellites, utterances
    topology.stop_all()


def send(satellite, path, audio, rate, width):
    if path in B64:
        satellite.send(Message(B64[path], {"audio": base64.b64encode(audio).decode(), "lang": "en-US",
                                           "sample_rate": rate, "sample_width": width},
                               {"session": Session("abc", lang="en-US").serialize()}))
    else:
        satellite.send(HiveMessage(HiveMessageType.BINARY, payload=audio, bin_type=BINARY[path],
                                   metadata={"sample_rate": rate, "sample_width": width, "lang": "en-US"}))


def texts(satellite, utterances):
    """What the server heard from the satellite: its transcripts, and its utterances on the agent bus."""
    answers = [message.payload["data"].get("transcriptions", [])
               for message in satellite.recorder.received(HiveMessageType.BUS.value, direction="in")]
    return ([text for transcriptions in answers for text, _ in transcriptions]
            + [m.data["utterances"][0] for m in utterances if m.context["source"] == satellite.peer])


def wait_for(condition, seconds=10):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.02)


XFAIL = pytest.mark.xfail(strict=True, raises=AssertionError, reason="hivemind-audio-binary-protocol#83")


@pytest.mark.parametrize("path", ["transcribe", "handle", "b64_transcribe", "b64_audio", "microphone"])
@pytest.mark.parametrize("formats", [
    ((16000, 2), (16000, 2)),
    pytest.param(((44100, 2), (48000, 2)), marks=XFAIL),
    pytest.param(((48000, 4), (8000, 1)), marks=XFAIL),
], ids=str)
def test_each_satellite_is_heard_in_its_own_format(mesh, path, formats):
    (first, second), utterances = mesh
    speech = [tone(hertz, rate, width) for hertz, (rate, width) in zip((440, 880), formats)]
    size = 4096 if path == "microphone" else max(map(len, speech))

    for start in range(0, max(map(len, speech)), size):  # the frames of the two streams alternate
        for satellite, audio, (rate, width) in zip((first, second), speech, formats):
            if audio[start:start + size]:
                send(satellite, path, audio[start:start + size], rate, width)
    wait_for(lambda: texts(first, utterances) and texts(second, utterances))

    assert texts(first, utterances) == ["440 hertz"]
    assert texts(second, utterances) == ["880 hertz"]
