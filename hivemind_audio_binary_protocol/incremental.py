"""Incremental speech recognition for the binary STT requests (config ``stt_incremental``).

A satellite that uploads its question as one binary message (bin_type 4 or 5) sends it in Noise chunks while the
person is still finishing the sentence: hivemind-core reassembles them in ``NoiseTransport`` and calls this plugin
only when the last chunk is in, so the recogniser starts after the upload ended. The Thalovant Mini closes its
upload after 300 ms of quiet; the quiet itself reaches the hub as the last chunks.

This module lets the plugin see the stream as it arrives, and start the recogniser on the audio received so far
as soon as the stream has gone quiet (a speculative transcription). When the upload ends:

* if only quiet followed the audio that was transcribed, that transcription is the answer (it was started
  ``head start`` ms earlier than the one-shot transcription would have been);
* if anything else followed (the person spoke again), it is thrown away and the whole upload is transcribed as
  before, so the answer is never worse than the one-shot path's.

Nothing here changes what is on the wire or what the satellite is told. The recogniser sees audio that differs from
the upload only by the quiet that had not arrived yet.
"""
import array
import bisect
import json
import operator
import sys
import threading
import time
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from hivemind_bus_client.message import HiveMindBinaryPayloadType
from hivemind_core.protocol import HiveMindClientConnection
from ovos_utils.log import LOG

#: The ``decode`` of a BINARY wire frame starts with this 5-bit message type (HIVEMIND-WIRE-1 §4.2).
WIRE_TYPE_BINARY = 12
#: Binary payload types that carry one whole spoken question.
STT_BIN_TYPES = (int(HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE), int(HiveMindBinaryPayloadType.STT_AUDIO_HANDLE))

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
FRAME_SAMPLES = SAMPLE_RATE // 50  # 20 ms
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH

#: Quiet that starts a speculative transcription (ms).
DEFAULT_QUIET_MS = 140
#: Speculative transcriptions one upload may start; a question with long pauses does not flood the recogniser.
DEFAULT_MAX_SPECULATIONS = 2
#: Audio that must have arrived before a speculation is worth it (ms).
DEFAULT_MIN_AUDIO_MS = 1000
#: Most audio that may follow the speculated prefix and still count as "only quiet" (ms).
DEFAULT_MAX_TAIL_MS = 500
#: The floor is this fraction of the way up the sorted levels seen so far (0 = the quietest level).
DEFAULT_FLOOR_PERCENTILE = 0.15
#: A frame is quiet when its level is at most this multiple of the floor.
DEFAULT_QUIET_RATIO = 1.4
#: Speech is heard when the loudest level reaches this multiple of the quietest.
DEFAULT_SPEECH_RATIO = 3.0
#: Threads that run speculative transcriptions.
DEFAULT_WORKERS = 2
#: Speculations waiting for a thread; beyond this none is started.
MAX_PENDING_SPECULATIONS = 4

#: A speculation that takes longer than this (the recogniser is slow or busy) counts as slow; see ``slow_ms``.
DEFAULT_SLOW_MS = 1200

#: Languages (primary subtags) whose speculative transcription raised the word error rate by no more than one point,
#: with 95% confidence (upper end of the interval), over 40 made-up sentences, 3 noise conditions, 3 speaker
#: factors: 120 turns each. ``stt_incremental_langs`` replaces it; ``*`` follows every language.
PROVEN_LANGS = ("cs", "da", "de", "en", "fr", "sl", "uk")

#: Uploads between two log lines with the counters.
STATS_EVERY = 50

#: Seconds speculations stay off after the recogniser answered slowly or failed.
DEFAULT_COOLDOWN_SECONDS = 30.0
#: How long a finished upload waits for its speculative transcription before it transcribes on its own (s).
DEFAULT_WAIT_SECONDS = 2.5
#: A stream that has not moved for this long is forgotten (s).
STREAM_TTL = 120.0
#: Audio kept per stream (bytes): 5 minutes at 16 kHz, 16 bit. A longer stream is not followed.
MAX_STREAM_BYTES = 5 * 60 * SAMPLE_RATE * SAMPLE_WIDTH
#: Streams followed at once; a hub with more clients than this talking at the same moment follows none beyond.
MAX_STREAMS = 256


class _NeedMore(Exception):
    """The frame is cut short of what the header needs."""


class _Bits:
    """A read cursor over the first bytes of a WIRE-1 binary frame."""

    def __init__(self, data: bytes) -> None:
        self.data = bytes(data)
        self.pos = 0

    def read(self, count: int) -> int:
        end = self.pos + count
        if end > len(self.data) * 8:
            raise _NeedMore()
        first, last = self.pos // 8, (end + 7) // 8
        chunk = int.from_bytes(self.data[first:last], "big")
        value = (chunk >> (last * 8 - end)) & ((1 << count) - 1) if count else 0
        self.pos = end
        return value


@dataclass(frozen=True)
class StreamHeader:
    """What the start of a binary frame says about its payload."""
    bin_type: int
    metadata: Dict[str, Any]
    audio_offset: int  # byte offset of the payload in the frame


def parse_stream_header(frame: bytes) -> Optional[StreamHeader]:
    """Read the header of a WIRE-1 binary frame from its first bytes.

    Args:
        frame: The start of a reassembled frame (as much as has arrived).

    Returns:
        The header, or ``None`` when more bytes are needed to read it.

    Raises:
        ValueError: The frame is not a binary HiveMessage whose payload type is one of the STT types, or its
            header is unreadable. The caller does not follow such a frame.
    """
    bits = _Bits(frame)
    try:
        skipped = 0
        while not bits.read(1):  # the left padding
            skipped += 1
            if skipped > 8:
                raise ValueError("no frame marker")
        if bits.read(1):  # versioned
            if bits.read(8) > 1:
                raise ValueError("unsupported frame version")
        if bits.read(5) != WIRE_TYPE_BINARY:
            raise ValueError("not a binary message")
        compressed = bool(bits.read(1))
        length = bits.read(8)
        raw = bytes(bits.read(8) for _ in range(length))
        bin_type = bits.read(4)
    except _NeedMore:
        return None
    if bin_type not in STT_BIN_TYPES:
        raise ValueError("not an STT payload")
    if bits.pos % 8:
        raise ValueError("payload is not byte aligned")
    try:
        text = zlib.decompress(raw).decode("utf-8") if compressed else raw.decode("utf-8")
        metadata = json.loads(text) if raw else {}
    except (ValueError, zlib.error) as e:
        raise ValueError(f"unreadable metadata: {type(e).__name__}") from e
    if not isinstance(metadata, dict):
        raise ValueError("metadata is not an object")
    return StreamHeader(bin_type, metadata, bits.pos // 8)


def _frame_powers(pcm: bytes) -> List[float]:
    """Mean square of each whole 20 ms frame of signed 16-bit little-endian samples."""
    out = []
    for start in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES):
        samples = array.array("h", pcm[start:start + FRAME_BYTES])
        if sys.byteorder == "big":
            samples.byteswap()
        out.append(sum(map(operator.mul, samples, samples)) / FRAME_SAMPLES)
    return out


class QuietTracker:
    """Follows a stream's level to tell when speech has given way to quiet.

    The level is the RMS of a 60 ms window. The floor is a low percentile (``DEFAULT_FLOOR_PERCENTILE``) of the levels
    seen so far, which stays honest in a room whose noise rises and falls where the single quietest level would not;
    speech has been heard once the loudest level is ``speech_ratio`` times the floor; the stream is quiet while the
    level stays within ``quiet_ratio`` times the floor. No level is absolute, so a loud room and a quiet one are told
    apart the same way, and a stream that never rises above its own floor is never "quiet after speech".
    """

    def __init__(self, quiet_ratio: float = DEFAULT_QUIET_RATIO, speech_ratio: float = DEFAULT_SPEECH_RATIO,
                 floor_percentile: float = DEFAULT_FLOOR_PERCENTILE) -> None:
        self.quiet_ratio = quiet_ratio
        self.speech_ratio = speech_ratio
        self.floor_percentile = floor_percentile
        self._powers: List[float] = []
        self._levels: List[float] = []  # every window level so far, sorted (bounded by MAX_STREAM_BYTES)
        self._rest = b""
        self.floor: Optional[float] = None
        self.peak = 0.0
        self.quiet_frames = 0
        self.speech_seen = False
        self._offset = 0  # bytes of whole frames fed so far
        #: The offset where the last window that was not quiet ended: every window ending after it is quiet.
        self.loud_end = 0

    @staticmethod
    def _level(powers: List[float]) -> float:
        window = powers[-3:]
        return (sum(window) / len(window)) ** 0.5

    def feed(self, pcm: bytes) -> None:
        """Take the next bytes of the stream (any length; a partial frame waits for the rest)."""
        data = self._rest + pcm
        whole = len(data) - len(data) % FRAME_BYTES
        self._rest = data[whole:]
        for power in _frame_powers(data[:whole]):
            self._offset += FRAME_BYTES
            self._powers.append(power)
            if len(self._powers) > 3:
                del self._powers[0]
            if len(self._powers) < 3:
                continue
            level = self._level(self._powers)
            bisect.insort(self._levels, level)
            self.floor = max(self._levels[int(self.floor_percentile * (len(self._levels) - 1))], 1.0)
            self.peak = max(self.peak, level)
            self.speech_seen = self.speech_seen or self.peak >= self.speech_ratio * self.floor
            self.quiet_frames = self.quiet_frames + 1 if level <= self.quiet_ratio * self.floor else 0
            if self.quiet_frames == 0:
                self.loud_end = self._offset

    @property
    def quiet_ms(self) -> int:
        """How long the stream has been quiet since speech was heard (0 if it has not been heard or is not quiet)."""
        return self.quiet_frames * 20 if self.speech_seen else 0

    def is_quiet(self, pcm: bytes) -> bool:
        """True when ``pcm``, which follows what was fed, is all quiet by this stream's own floor."""
        if not self.speech_seen or self.floor is None:
            return False
        powers = list(self._powers)
        data = self._rest + pcm
        for power in _frame_powers(data[:len(data) - len(data) % FRAME_BYTES]):
            powers.append(power)
            if self._level(powers) > self.quiet_ratio * self.floor:
                return False
        # a partial frame at the end is shorter than 20 ms: it cannot hold a syllable, but it is judged on its own
        rest = data[len(data) - len(data) % FRAME_BYTES:]
        rest = rest[:len(rest) - len(rest) % SAMPLE_WIDTH]
        if rest:
            samples = array.array("h", rest)
            if sys.byteorder == "big":
                samples.byteswap()
            if (sum(map(operator.mul, samples, samples)) / len(samples)) ** 0.5 > self.quiet_ratio * self.floor:
                return False
        return True


@dataclass
class Speculation:
    """One transcription started on the audio received so far."""
    audio: bytes
    future: Future
    started: float = field(default_factory=time.monotonic)


@dataclass
class _Stream:
    header: StreamHeader
    tracker: QuietTracker
    audio: bytearray = field(default_factory=bytearray)
    seen: int = 0  # bytes of the reassembly buffer read so far
    specs: List[Speculation] = field(default_factory=list)
    armed: bool = True  # a new speculation may start (sound came back since the last one)
    complete: bool = False  # the upload's last chunk is in
    ignored: bool = False  # the upload is not followed (language off the list, refused, too long); only its end is watched
    client: Any = None  # the connection the upload comes from
    touched: float = field(default_factory=time.monotonic)


class IncrementalSTT:
    """Starts transcriptions on a satellite's question while it is still arriving, and hands them to its end.

    ``on_partial`` is called as chunks arrive (on the transport thread, so it only reads and does arithmetic); the
    transcriptions run on a small pool of their own, never on the thread that runs the final transcription and
    never in the TTS pool. ``take`` is called when the whole upload is in.
    """

    def __init__(self, transcribe: Callable[[bytes, int, int, Optional[str]], Any],
                 quiet_ms: int = DEFAULT_QUIET_MS,
                 max_speculations: int = DEFAULT_MAX_SPECULATIONS,
                 min_audio_ms: int = DEFAULT_MIN_AUDIO_MS,
                 max_tail_ms: int = DEFAULT_MAX_TAIL_MS,
                 quiet_ratio: float = DEFAULT_QUIET_RATIO,
                 speech_ratio: float = DEFAULT_SPEECH_RATIO,
                 workers: int = DEFAULT_WORKERS,
                 langs: Optional[Iterable[str]] = None,
                 max_pending: int = MAX_PENDING_SPECULATIONS,
                 wait_seconds: float = DEFAULT_WAIT_SECONDS,
                 slow_ms: int = DEFAULT_SLOW_MS,
                 cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
                 owns: Optional[Callable[[Any], bool]] = None,
                 admit: Optional[Callable[[Any, bytes], bool]] = None) -> None:
        """
        Args:
            transcribe: ``(audio, sample_rate, sample_width, lang)`` to whatever the final transcription returns.
            quiet_ms: Quiet at the end of the audio so far that starts a speculation.
            max_speculations: Speculations one upload may start.
            min_audio_ms: Audio needed before a speculation starts.
            max_tail_ms: Most audio after the speculated prefix that may still count as quiet.
            quiet_ratio: See ``QuietTracker``.
            speech_ratio: See ``QuietTracker``.
            workers: Threads for speculations.
            langs: Languages (primary subtags, ``fr`` for ``fr-FR``) whose uploads are followed. Empty or ``None``
                follows every language; a stream whose metadata carries no language is then not followed.
            max_pending: Speculations in flight across all uploads.
            wait_seconds: Longest an upload's end waits for its speculation before it is transcribed whole.
            slow_ms: A speculation slower than this, or one that failed, switches speculations off.
            cooldown_seconds: How long they stay off.
            owns: ``owns(client)`` says whether a connection belongs to the hub this engine works for; the tap sees
                every connection in the process, so a connection of another hub is not followed. ``None`` follows all.
            admit: ``admit(client, audio)`` says whether the hub's binary admission would let that audio in; asked
                before every speculation of an upload, so the recogniser never hears audio the hub refuses, even when
                a client's rights change in the middle of it.
                ``None`` admits all.
        """
        self._transcribe = transcribe
        self.quiet_ms = quiet_ms
        self.max_speculations = max_speculations
        self.min_audio_ms = min_audio_ms
        self.max_tail_ms = max_tail_ms
        self.quiet_ratio = quiet_ratio
        self.speech_ratio = speech_ratio
        self.langs = frozenset(_primary_lang(x) for x in (langs or ()) if x)
        self.max_pending = max_pending
        self.wait_seconds = wait_seconds
        self.slow_ms = slow_ms
        self.cooldown_seconds = cooldown_seconds
        self._off_until = 0.0
        self.owns = owns
        self.admit = admit
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="stt-spec")
        self._lock = threading.Lock()
        self._streams: Dict[str, _Stream] = {}
        self._pending = 0
        #: Counts for the operator: how uploads ended (never anything said).
        self.stats: Dict[str, int] = {"streams": 0, "speculations": 0, "hits": 0, "speech_again": 0,
                                      "not_followed": 0, "failed": 0, "head_start_ms_total": 0,
                                      "language_off": 0, "backed_off": 0, "empty": 0, "refused": 0}

    # -- the transport thread -------------------------------------------------------------------------------

    def on_partial(self, peer: str, frame: bytes, client: Any = None) -> None:
        """Take what has arrived of a multi-chunk message from ``peer``.

        Args:
            peer: The connection.
            frame: The reassembly buffer so far (the whole frame from its first byte).
            client: The connection object (for ``owns`` and ``admit``).
        """
        stream = self._streams.get(peer)
        if stream is not None and (stream.complete or len(frame) < stream.seen):
            stream = None  # a new message began
            self._streams.pop(peer, None)
        if stream is None:
            if len(self._streams) >= MAX_STREAMS:
                self._forget_stale()
                if len(self._streams) >= MAX_STREAMS:
                    return
            if self.owns is not None and not self.owns(client):
                return  # another hub's connection
            try:
                header = parse_stream_header(bytes(frame[:512]))
            except ValueError:
                return
            if header is None:
                return  # the header is not all in yet: look again with the next chunk
            md = header.metadata
            if md.get("sample_rate", SAMPLE_RATE) != SAMPLE_RATE or md.get("sample_width", SAMPLE_WIDTH) != SAMPLE_WIDTH:
                return
            stream = _Stream(header, QuietTracker(self.quiet_ratio, self.speech_ratio), seen=header.audio_offset,
                             client=client)
            if self.langs and _primary_lang(md.get("lang")) not in self.langs:
                stream.ignored = True
                self.stats["language_off"] += 1
            self._streams[peer] = stream
            self.stats["streams"] += 1
            if self.stats["streams"] % STATS_EVERY == 0:
                LOG.info(f"stt_incremental: {self.stats}")  # counts only, nothing said
        if stream.ignored:
            stream.seen = len(frame)
            stream.touched = time.monotonic()
            return
        if len(stream.audio) + len(frame) - stream.seen > MAX_STREAM_BYTES:
            # too long to follow: keep the entry, so the next chunks of this upload do not start a new stream and copy
            stream.ignored = True
            stream.audio = bytearray()
            stream.seen = len(frame)
            return
        new = bytes(frame[stream.seen:])
        if not new:
            return
        stream.seen += len(new)
        stream.touched = time.monotonic()
        stream.audio += new
        stream.tracker.feed(new)
        self._maybe_speculate(stream)

    def on_message(self, peer: str) -> None:
        """The last chunk of a message from ``peer`` is in: its stream, if any, is complete."""
        stream = self._streams.get(peer)
        if stream is not None:
            stream.complete = True

    def _maybe_speculate(self, stream: _Stream) -> None:
        tracker = stream.tracker
        if tracker.quiet_frames == 0:
            stream.armed = True
        if not (stream.armed and tracker.quiet_ms >= self.quiet_ms and len(stream.specs) < self.max_speculations):
            return
        if len(stream.audio) < self.min_audio_ms * SAMPLE_RATE * SAMPLE_WIDTH // 1000 or self._pending >= self.max_pending:
            return
        if time.monotonic() < self._off_until:
            self.stats["backed_off"] += 1
            return
        audio = bytes(stream.audio[:len(stream.audio) - len(stream.audio) % SAMPLE_WIDTH])  # whole samples only
        if self.admit is not None:  # asked before every speculation: a client's rights can change mid-upload
            try:
                admitted = bool(stream.client is not None and self.admit(stream.client, audio))
            except Exception as e:  # no admission decision: do not send the audio anywhere
                LOG.warning(f"stt_incremental: the admission check failed ({type(e).__name__}); not following")
                admitted = False
            if not admitted:
                stream.ignored = True
                self.stats["refused"] += 1
                return
        stream.armed = False
        md = stream.header.metadata
        with self._lock:
            self._pending += 1
        self.stats["speculations"] += 1
        future = self._pool.submit(self._run, audio, md.get("lang"))
        stream.specs.append(Speculation(audio, future))

    def _run(self, audio: bytes, lang: Optional[str]) -> Any:
        started = time.monotonic()
        failed = True
        try:
            out = self._transcribe(audio, SAMPLE_RATE, SAMPLE_WIDTH, lang)
            failed = False
            return out
        finally:
            with self._lock:
                self._pending -= 1
                if failed or (time.monotonic() - started) * 1000 > self.slow_ms:
                    self._off_until = time.monotonic() + self.cooldown_seconds

    # -- the end of the upload ------------------------------------------------------------------------------

    def take(self, peer: str, bin_data: bytes, lang: Optional[str]) -> Optional[Speculation]:
        """The speculation that stands for the finished upload, or ``None`` if it must be transcribed whole.

        Args:
            peer: The connection.
            bin_data: The whole upload's audio.
            lang: The language the request carries.

        Returns:
            A speculation whose audio is the upload's beginning and only quiet follows it.
        """
        stream = self._streams.pop(peer, None)
        if stream is None or stream.ignored:
            return None
        if not stream.specs:
            self.stats["not_followed"] += 1
            return None
        if lang != stream.header.metadata.get("lang"):
            self.stats["not_followed"] += 1
            return None
        # the latest speculation whose audio is the upload's beginning
        for spec in reversed(stream.specs):
            prefix = len(spec.audio)
            if prefix <= len(bin_data) and bin_data[:prefix] == spec.audio:
                break
        else:
            self.stats["not_followed"] += 1
            return None
        if not self._only_quiet_follows(stream, bin_data, prefix):
            self.stats["speech_again"] += 1
            return None
        return spec

    def _only_quiet_follows(self, stream: _Stream, bin_data: bytes, prefix: int) -> bool:
        """True when everything in ``bin_data`` after its first ``prefix`` bytes is quiet.

        The tracker has followed the stream up to ``len(stream.audio)``: the part of the tail it saw must be inside
        its trailing quiet run, and the rest (the last chunk, which only arrived with the message) is judged here.
        """
        if len(bin_data) - prefix > self.max_tail_ms * SAMPLE_RATE * SAMPLE_WIDTH // 1000:
            return False
        seen = len(stream.audio)
        if seen < prefix or seen > len(bin_data) or bin_data[prefix:seen] != bytes(stream.audio[prefix:seen]):
            return False
        if stream.tracker.loud_end > prefix:  # a window that was not quiet ended after the speculated audio
            return False
        return stream.tracker.is_quiet(bin_data[seen:])

    def result(self, spec: Speculation, timeout: Optional[float] = None) -> Any:
        """The speculation's transcription; raises what it raised, or ``TimeoutError``.

        Args:
            spec: What ``take`` returned.
            timeout: Seconds to wait; ``wait_seconds`` when ``None``. After a timeout the upload is transcribed
                whole and the speculation's result is ignored.
        """
        return spec.future.result(timeout=self.wait_seconds if timeout is None else timeout)

    def hit(self) -> None:
        """The protocol answered with a speculation's transcription."""
        self.stats["hits"] += 1

    def missed(self) -> None:
        """A speculation could not be used (it failed or timed out): speculations stop for the cool-down."""
        self.stats["failed"] += 1
        with self._lock:
            self._off_until = max(self._off_until, time.monotonic() + self.cooldown_seconds)

    def head_start(self, spec: Speculation, tail_bytes: int) -> int:
        """Milliseconds of audio that had not arrived when the speculation started."""
        ms = tail_bytes * 1000 // (SAMPLE_RATE * SAMPLE_WIDTH)
        self.stats["head_start_ms_total"] += ms
        return ms

    # -- housekeeping ---------------------------------------------------------------------------------------

    def drop(self, peer: str) -> None:
        """Forget ``peer``'s stream (it disconnected). A speculation in flight finishes and is not used."""
        self._streams.pop(peer, None)

    def _forget_stale(self) -> None:
        now = time.monotonic()
        for peer in [p for p, s in list(self._streams.items()) if now - s.touched > STREAM_TTL]:
            self._streams.pop(peer, None)

    def shutdown(self) -> None:
        """Stop the speculation threads."""
        self._pool.shutdown(wait=False, cancel_futures=True)


def _primary_lang(lang: Any) -> str:
    """``fr`` for ``fr-FR``, ``fr_CA`` or ``FR``; an empty string for no language."""
    return str(lang or "").replace("_", "-").split("-")[0].strip().lower()


# -- seeing the chunks arrive --------------------------------------------------------------------------------

_tap_lock = threading.Lock()
_tap_original: Optional[Callable[..., Any]] = None
_tap_engines: Set["IncrementalSTT"] = set()


def _make_tapped_decode(original: Callable[..., Any]) -> Callable[..., Any]:
    """The wrapper that goes in place of ``HiveMindClientConnection.decode``, bound to the decoder it wraps, so a
    decode that started before ``remove_tap`` still has its decoder.

    It calls ``original``, then looks at the message being reassembled.

    ``NoiseTransport.decrypt_frame`` buffers the chunks of a multi-chunk message and returns ``None`` until the last
    one; the buffer is what the engines read. A failure here must never fail the connection: the tap logs it once
    and the engines stop following that connection.
    """
    def tapped_decode(self: HiveMindClientConnection, payload: Any) -> Any:
        message = original(self, payload)
        engines = tuple(_tap_engines)
        if not engines:
            return message
        try:
            if message is not None:
                for engine in engines:
                    engine.on_message(self.peer)
                return message
            transport = getattr(self, "noise_transport", None)
            frame = getattr(transport, "_reasm", None)
            if frame is not None and not getattr(transport, "_reasm_is_json", False):
                for engine in engines:
                    engine.on_partial(self.peer, frame, self)
        except Exception as e:  # never fail a connection for an optimisation
            LOG.warning(f"stt_incremental: following {getattr(self, 'peer', '?')} failed ({type(e).__name__}); "
                        f"it is transcribed whole")
            for engine in engines:
                engine.drop(getattr(self, "peer", ""))
        return message

    return tapped_decode


def install_tap(engine: IncrementalSTT) -> None:
    """Let ``engine`` see the chunks of every connection's multi-chunk messages (once per process)."""
    global _tap_original
    with _tap_lock:
        if _tap_original is None:
            _tap_original = HiveMindClientConnection.decode
            HiveMindClientConnection.decode = _make_tapped_decode(_tap_original)
        _tap_engines.add(engine)


def remove_tap(engine: IncrementalSTT) -> None:
    """Stop feeding ``engine``; the last one out restores ``decode``."""
    global _tap_original
    with _tap_lock:
        _tap_engines.discard(engine)
        if not _tap_engines and _tap_original is not None:
            HiveMindClientConnection.decode = _tap_original
            _tap_original = None
