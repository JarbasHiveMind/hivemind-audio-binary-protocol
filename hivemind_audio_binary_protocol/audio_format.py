"""The conversion of a satellite's speech to the format that the speech plugins get.

A satellite states the sample rate and the sample width of its audio in the
metadata of the binary payload, or in the fields of the base64 message.
"""
# Python has no audioop from 3.13 on; ovos-plugin-manager installs audioop-lts there
import audioop
from typing import Any

from ovos_plugin_manager.utils.audio import AudioData

#: What the STT, VAD and wake word plugins get: signed 16-bit mono PCM at 16 kHz,
#: the default format of HIVEMIND-AUDIO-1 §2.
SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2

#: The rates that are converted. Without the lower limit, a payload that states
#: 1 Hz would become 16000 times larger.
MIN_SAMPLE_RATE = 8000
MAX_SAMPLE_RATE = 384000


def can_convert(sample_rate: Any, sample_width: Any) -> bool:
    """True when audio of the stated format can be converted. The peer states it, so it can be any JSON value."""
    if type(sample_rate) not in (int, float) or type(sample_width) not in (int, float):
        return False
    return (MIN_SAMPLE_RATE <= sample_rate <= MAX_SAMPLE_RATE and sample_rate == int(sample_rate)
            and sample_width in (1, 2, 3, 4))


class SpeechConverter:
    """Converts mono PCM of one format to ``SAMPLE_RATE`` and ``SAMPLE_WIDTH``.

    It keeps its state between two calls, so the frames of a stream join
    without a click. Each stream needs a converter of its own.
    """

    def __init__(self, sample_rate: int = SAMPLE_RATE, sample_width: int = SAMPLE_WIDTH) -> None:
        self.sample_rate = int(sample_rate)
        self.sample_width = int(sample_width)
        self._rest = b""  # the start of a sample whose other bytes are in the next frame
        self._state = None

    @property
    def format(self) -> tuple[int, int]:
        return self.sample_rate, self.sample_width

    @property
    def is_identity(self) -> bool:
        """True when the audio has the right format already."""
        return self.format == (SAMPLE_RATE, SAMPLE_WIDTH)

    def convert(self, frame: bytes) -> bytes:
        """The converted samples of ``frame``, which is returned as it is when it has the right format already."""
        if self.is_identity:
            return frame
        frame = self._rest + frame
        whole = len(frame) - len(frame) % self.sample_width
        frame, self._rest = frame[:whole], frame[whole:]
        if self.sample_width == 1:
            frame = audioop.bias(frame, 1, -128)  # 8-bit PCM is unsigned
        frame = audioop.lin2lin(frame, self.sample_width, SAMPLE_WIDTH)
        frame, self._state = audioop.ratecv(frame, SAMPLE_WIDTH, 1, self.sample_rate, SAMPLE_RATE, self._state)
        return frame


def speech(audio: bytes, sample_rate: int, sample_width: int) -> AudioData:
    """One complete utterance in the format that the speech plugins get."""
    return AudioData(SpeechConverter(sample_rate, sample_width).convert(audio), SAMPLE_RATE, SAMPLE_WIDTH)
