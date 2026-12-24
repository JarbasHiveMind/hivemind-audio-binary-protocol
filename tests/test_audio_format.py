"""The conversion of speech to 16 kHz 16-bit PCM, and the refusal of a format that can not be converted."""
import math
import struct
from unittest.mock import MagicMock

import pytest
from hivemind_bus_client.message import HiveMessageType

from hivemind_audio_binary_protocol.audio_format import SpeechConverter, can_convert, speech
from hivemind_audio_binary_protocol.protocol import MIN_CHUNK, STREAM_GAP, AudioBinaryProtocol, FakeMicrophone

RATES = [8000, 16000, 22050, 44100, 48000, 384000]
WIDTHS = [1, 2, 3, 4]


def _level(rate, width, seconds=0.1):
    """A constant level, a quarter of full scale."""
    value = 160 if width == 1 else 1 << (8 * width - 3)  # 8-bit samples are unsigned
    return value.to_bytes(width, "little") * int(rate * seconds)


def _sweep(width, samples=4800):
    """Samples that all differ from their neighbours."""
    peak = 1 << (8 * width - 2)
    return b"".join((round(peak * math.sin(n * n / 9000)) + (128 if width == 1 else 0))
                    .to_bytes(width, "little", signed=width > 1) for n in range(samples))


def _samples(pcm):
    return struct.unpack(f"<{len(pcm) // 2}h", pcm)


@pytest.mark.parametrize("rate", RATES)
@pytest.mark.parametrize("width", WIDTHS)
def test_speech_keeps_its_length_and_its_level(rate, width):
    audio = speech(_level(rate, width), rate, width)

    assert (audio.sample_rate, audio.sample_width) == (16000, 2)
    samples = _samples(audio.frame_data)
    assert abs(len(samples) - 1600) <= 2
    # the converter starts from silence, so the first samples rise to the level
    assert all(abs(sample - 8192) <= 2 for sample in samples[10:])


@pytest.mark.parametrize("size", [1, 7, 1000, 4096])
@pytest.mark.parametrize("width", WIDTHS)
def test_the_frames_of_a_stream_join_without_a_click(width, size):
    """A frame can end in the middle of a sample: 4096 is not a multiple of 3."""
    stream = _sweep(width)
    converter = SpeechConverter(48000, width)
    frames = [converter.convert(stream[start:start + size]) for start in range(0, len(stream), size)]
    assert b"".join(frames) == SpeechConverter(48000, width).convert(stream)


def test_a_sample_that_is_cut_off_is_left_out():
    assert speech(_level(48000, 4) + b"\x01\x02\x03", 48000, 4).frame_data == speech(_level(48000, 4), 48000, 4).frame_data


def test_audio_in_the_right_format_is_not_changed():
    audio = b"RIFF and an odd number of bytes"
    assert speech(audio, 16000, 2).frame_data == audio


@pytest.mark.parametrize("rate", [*RATES, 16000.0])
def test_a_rate_that_can_be_converted(rate):
    assert can_convert(rate, 2)


@pytest.mark.parametrize("rate, width", [
    (7999, 2), (384001, 2), (0, 2), (-16000, 2), (44100.5, 2), (math.nan, 2), (math.inf, 2),
    (None, 2), ("48000", 2), ([48000], 2), (True, 2), (16000, 0), (16000, 5), (16000, 2.5), (16000, None), (16000, "2"), (16000, True),
], ids=str)
def test_a_format_that_can_not_be_converted(rate, width):
    assert not can_convert(rate, width)


# --- the microphone stream --------------------------------------------------

def _chunks(mic):
    return [mic.queue.get_nowait() for _ in range(mic.queue.qsize())]


@pytest.mark.parametrize("width", WIDTHS)
def test_no_chunk_of_a_converted_stream_is_too_short_for_the_vad(width):
    stream = _sweep(width, 48000)
    mic = FakeMicrophone()
    for start in range(0, len(stream), 4096):
        mic.put_audio(stream[start:start + 4096], 48000, width)

    chunks = _chunks(mic)
    assert min(map(len, chunks)) >= MIN_CHUNK
    converted = SpeechConverter(48000, width).convert(stream)
    assert b"".join(chunks) + mic.converted == converted


def test_a_stream_in_the_right_format_keeps_its_frames():
    mic = FakeMicrophone()
    frames = [b"\x01\x02" * 10, b"\x03\x04" * 700]
    for frame in frames:
        mic.put_audio(frame, 16000, 2)
    assert _chunks(mic) == frames


def test_a_stream_can_change_its_format():
    mic = FakeMicrophone()
    mic.put_audio(_level(48000, 4), 48000, 4)
    mic.put_audio(_level(44100, 2), 44100, 2)
    mic.put_audio(_level(16000, 2), 16000, 2)
    assert abs(len(b"".join(_chunks(mic))) - 9600) <= 8  # 300 ms


def test_a_stream_that_ends_in_the_middle_of_a_sample_does_not_shift_the_next_one():
    mic = FakeMicrophone()
    mic.put_audio(_level(48000, 3) + b"\x01", 48000, 3)
    _chunks(mic)
    mic.last_frame -= STREAM_GAP + 1

    mic.put_audio(_level(48000, 3), 48000, 3)
    assert b"".join(_chunks(mic)) == speech(_level(48000, 3), 48000, 3).frame_data


# --- the refusal ------------------------------------------------------------

def _make_protocol():
    proto = object.__new__(AudioBinaryProtocol)
    proto.listeners = {}
    proto.refused_streams = set()
    proto.plugins = MagicMock()
    proto.plugins.stt.transcribe.return_value = [("hello", 1.0)]
    proto.hm_protocol = MagicMock()
    proto.transform_audio = lambda audio: (audio, {})
    return proto


def _make_client():
    client = MagicMock()
    client.peer = "sat::1"
    client.sent = []
    client.send = client.sent.append
    return client


REFUSAL = ("recognizer_loop:speech.recognition.unknown",
           {"error": "unsupported_audio_format", "sample_rate": 16000, "sample_width": 2})


def _answers(client):
    assert all(m.msg_type == HiveMessageType.BUS for m in client.sent)
    return [(m.payload.msg_type, m.payload.data) for m in client.sent]


@pytest.mark.parametrize("handler", ["handle_stt_transcribe_request", "handle_stt_handle_request"])
@pytest.mark.parametrize("rate, width", [(1, 2), (48000, 5)])
def test_a_request_in_a_format_that_can_not_be_converted_is_refused(handler, rate, width):
    proto, client = _make_protocol(), _make_client()

    getattr(proto, handler)(b"\x00" * 32, rate, width, "en-us", client)

    assert _answers(client) == [REFUSAL]
    assert not proto.plugins.stt.transcribe.called
    assert not proto.hm_protocol.handle_inject_agent_msg.called


def test_a_stream_is_refused_once_and_can_go_on_in_another_format():
    proto, client = _make_protocol(), _make_client()
    mic = FakeMicrophone()
    proto.listeners = {client.peer: MagicMock(mic=mic)}

    for _ in range(3):
        proto.handle_microphone_input(b"\x00" * 4096, 48000, 5, client)
    assert _answers(client) == [REFUSAL]
    assert _chunks(mic) == []

    proto.handle_microphone_input(_level(48000, 2), 48000, 2, client)
    assert _answers(client) == [REFUSAL]
    assert abs(len(b"".join(_chunks(mic))) - 3200) <= 4

    proto.handle_microphone_input(b"\x00" * 4096, 48000, 5, client)
    assert _answers(client) == [REFUSAL, REFUSAL]
