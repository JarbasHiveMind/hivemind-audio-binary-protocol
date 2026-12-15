"""Incremental STT (``stt_incremental``): a question is transcribed when its audio goes quiet, before the upload ends.

The upload is a real binary frame (``get_bitstring``) cut into 3200-byte pieces by a real ``NoiseTransport`` and read
back by a real ``HiveMindClientConnection.decode``, so the tap reads the buffer hivemind-core's own reassembly keeps.
The STT is a stub that says how long the audio it was given was, so a test sees which audio each answer came from.
"""
import array
import random
import threading
import time
from unittest.mock import MagicMock

import pytest
from hivemind_bus_client import noise
from hivemind_bus_client.message import HiveMessageType, HiveMindBinaryPayloadType
from hivemind_bus_client.noise import NoiseTransport
from hivemind_bus_client.serialization import get_bitstring
from hivemind_core.protocol import HiveMindClientConnection
from hivemind_plugin_manager.policy import Verdict
from ovos_bus_client.message import Message

from hivemind_audio_binary_protocol import incremental
from hivemind_audio_binary_protocol.incremental import (IncrementalSTT, QuietTracker, parse_stream_header)
from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol, PluginOptions
from tests.test_tts_prefetch_small import (Client, CountingTTS, cache_dir,  # noqa: F401 (fixture)
                                           speak as reply_speak, wait_for)

RATE = 16000
CHUNK_BYTES = 3200  # 100 ms, what the Mini sends


def _pcm(seconds: float, amplitude: int, seed: int) -> bytes:
    rng = random.Random(seed)
    return array.array("h", (rng.randint(-amplitude, amplitude) for _ in range(int(seconds * RATE)))).tobytes()


def quiet(seconds: float, seed: int = 1) -> bytes:
    return _pcm(seconds, 60, seed)


def speech(seconds: float, seed: int = 2) -> bytes:
    return _pcm(seconds, 6000, seed)


#: What the Mini uploads: a little room noise, the question, then 300 ms of quiet.
def question(seconds: float = 1.0) -> bytes:
    return quiet(0.25) + speech(seconds) + quiet(0.30, seed=3)


class IdentityHandshake:
    """A finished handshake whose crypto does nothing: the transport's chunking and reassembly are the real ones."""
    handshake_finished = True
    remote_pubkey = None
    handshake_hash = None

    def encrypt(self, data: bytes) -> bytes:
        return bytes(data)

    def decrypt(self, data: bytes) -> bytes:
        return bytes(data)


class Board:
    """A satellite on one end of a Noise session and the hub's connection object on the other."""

    def __init__(self, name: str = "Zoé Bérubé's Mini"):
        self.sent: list = []
        self.conn = HiveMindClientConnection(key="k", send_msg=lambda *a, **k: None,
                                             disconnect=lambda *a, **k: None, name=name,
                                             hm_protocol=MagicMock())
        self.conn.noise_transport = NoiseTransport(IdentityHandshake())
        self.conn.send = self.sent.append
        self.tx = NoiseTransport(IdentityHandshake())
        self.peer = self.conn.peer

    def join(self, proto: AudioBinaryProtocol) -> "Board":
        """Make this connection one of ``proto``'s hub."""
        self.conn.hm_protocol = proto.hm_protocol
        return self

    @staticmethod
    def frame(pcm: bytes, lang: str = "fr-FR", bin_type=HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE,
              metadata: dict = None) -> bytes:
        meta = {"lang": lang, "sample_rate": 16000, "sample_width": 2} if metadata is None else metadata
        return get_bitstring(HiveMessageType.BINARY, pcm, None, meta, bin_type).bytes

    def wire(self, frame: bytes) -> list:
        out: list = []
        self.tx.send_message(frame, out.append)
        return out

    def upload(self, proto: AudioBinaryProtocol, pcm: bytes, upto: int = None, **kw):
        """Send ``pcm`` (up to ``upto`` wire pieces) through the hub's decode; hand a finished message to the
        protocol as hivemind-core does. Returns the message when the upload completed."""
        self.join(proto)
        pieces = self.wire(self.frame(pcm, **kw))
        for raw in pieces[:upto]:
            message = self.conn.decode(raw)
            if message is not None:
                md = message.metadata
                handler = (proto.handle_stt_transcribe_request
                           if message.bin_type == HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE
                           else proto.handle_stt_handle_request)
                handler(message.payload, md.get("sample_rate", 16000), md.get("sample_width", 2),
                        md.get("lang"), self.conn)
                return message
        return None

    def replies(self, msg_type: str = "recognizer_loop:transcribe.response") -> list:
        return [m.payload for m in self.sent
                if m.msg_type == HiveMessageType.BUS and m.payload.msg_type == msg_type]


class StubSTT:
    """Says "heard <seconds>" for the audio it is given; holds, fails or counts on request."""

    def __init__(self):
        self.calls: list = []  # audio lengths in bytes
        self.gate = threading.Event()
        self.gate.set()
        self.fail_calls: set = set()
        self.empty_calls: set = set()
        self.slow_calls: dict = {}  # call number -> seconds to hold
        self._lock = threading.Lock()

    def transcribe(self, audio, lang=None):
        with self._lock:
            self.calls.append(len(audio.frame_data))
            n = len(self.calls)
        assert self.gate.wait(10), "test gate never opened"
        if n in self.slow_calls:
            time.sleep(self.slow_calls[n])
        if n in self.fail_calls:
            raise ConnectionError("the STT server answered 503")
        if n in self.empty_calls:
            return [("  ", 1.0)]
        return [(f"heard {len(audio.frame_data)}", 1.0)]


@pytest.fixture(autouse=True)
def no_environment_overrides(monkeypatch):
    """The defaults are tested as defaults, whatever the machine running the tests exports."""
    monkeypatch.delenv("HIVEMIND_AUDIO_STT_INCREMENTAL", raising=False)
    monkeypatch.delenv("HIVEMIND_AUDIO_STT_INCREMENTAL_LANGS", raising=False)


@pytest.fixture(autouse=True)
def small_noise_chunks(monkeypatch):
    """The Mini's uploads travel in 3200-byte Noise chunks (thalovant 1.2.12a1+thalovant.1)."""
    monkeypatch.setattr(noise, "CHUNK_SIZE", CHUNK_BYTES)


def make_proto(stt: StubSTT, config: dict = None, tts=None) -> AudioBinaryProtocol:
    agent = MagicMock()
    agent.bus = __import__("ovos_utils.fakebus", fromlist=["FakeBus"]).FakeBus()
    proto = AudioBinaryProtocol(
        agent_protocol=agent,
        plugins=PluginOptions(wakeword="dummy", tts=tts or MagicMock(), stt=stt, vad=MagicMock()),
        config={"hotwords": {"dummy": {"module": "stub"}}, "stt_incremental": True,
                "tts_prefetch": False, "stt_incremental_langs": "*", **(config or {})},
    )
    proto.hm_protocol = MagicMock()
    proto.hm_protocol.policy_chain.review_binary.side_effect = lambda payload, client: Verdict.allow()
    return proto


@pytest.fixture
def stt():
    return StubSTT()


@pytest.fixture
def proto(stt):
    p = make_proto(stt)
    yield p
    p.stop_incremental()


def settle(proto: AudioBinaryProtocol) -> None:
    proto._stt_worker().join()


# -- the header ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("compressed", [None, True, False])
@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("bin_type", [HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE,
                                      HiveMindBinaryPayloadType.STT_AUDIO_HANDLE])
def test_the_header_of_a_real_frame_is_read_from_its_first_bytes(compressed, versioned, bin_type):
    pcm = speech(0.2)
    meta = {"lang": "sl-SI", "sample_rate": 16000, "sample_width": 2}
    frame = get_bitstring(HiveMessageType.BINARY, pcm, compressed, meta, bin_type, versioned=versioned).bytes
    header = parse_stream_header(frame[:CHUNK_BYTES])
    assert header.metadata == meta and header.bin_type == int(bin_type)
    assert frame[header.audio_offset:] == pcm


def test_a_header_cut_short_asks_for_more_and_other_frames_are_not_followed():
    frame = Board.frame(speech(0.2))
    assert parse_stream_header(frame[:2]) is None
    for other in (HiveMindBinaryPayloadType.RAW_AUDIO, HiveMindBinaryPayloadType.TTS_AUDIO):
        with pytest.raises(ValueError):
            parse_stream_header(Board.frame(speech(0.2), bin_type=other))
    with pytest.raises(ValueError):
        parse_stream_header(get_bitstring(HiveMessageType.BUS, {"type": "x", "data": {}, "context": {}}).bytes)


# -- the quiet tracker --------------------------------------------------------------------------------------------

def test_quiet_after_speech_is_counted_and_quiet_alone_is_not():
    tracker = QuietTracker()
    tracker.feed(quiet(0.5))
    assert tracker.quiet_ms == 0, "a stream that never spoke is not quiet 'after speech'"
    tracker.feed(speech(0.6))
    assert tracker.quiet_ms == 0
    tracker.feed(quiet(0.2))
    assert 120 <= tracker.quiet_ms <= 200


def test_a_loud_room_is_told_from_speech_by_its_own_floor():
    tracker = QuietTracker()
    tracker.feed(_pcm(0.5, 1500, 5))      # a loud room
    tracker.feed(_pcm(0.6, 9000, 6))      # speech over it
    tracker.feed(_pcm(0.2, 1500, 7))      # the room again
    assert tracker.quiet_ms >= 100


def test_a_tail_is_quiet_only_when_every_frame_of_it_is():
    tracker = QuietTracker()
    tracker.feed(quiet(0.25) + speech(1.0) + quiet(0.1, seed=8))  # a speculation starts after 100 ms of quiet
    assert tracker.is_quiet(quiet(0.2, seed=9))
    assert not tracker.is_quiet(quiet(0.1, seed=9) + speech(0.1) + quiet(0.1, seed=9))


# -- a question, end to end ---------------------------------------------------------------------------------------

def test_a_question_that_ends_in_quiet_is_answered_from_the_audio_that_arrived_before_its_end(proto, stt):
    board = Board()
    pcm = question()
    board.upload(proto, pcm)
    settle(proto)

    (reply,) = board.replies()
    assert len(stt.calls) == 1, "the finished upload was transcribed again"
    assert stt.calls[0] < len(pcm), "the speculation did not start before the end"
    assert len(pcm) - stt.calls[0] >= 40 * 32, "the speculation started less than 40 ms before the end"
    assert stt.calls[0] % 2 == 0, "the speculation was given half a sample"
    assert reply.data["transcriptions"] == [[f"heard {stt.calls[0]}", 1.0]] or \
        reply.data["transcriptions"] == [(f"heard {stt.calls[0]}", 1.0)]
    assert reply.data["lang"] == "fr-FR"
    assert proto._incremental.stats["hits"] == 1


def test_the_handle_request_injects_the_utterance_from_the_speculation(proto, stt):
    board = Board()
    pcm = question()
    board.upload(proto, pcm, bin_type=HiveMindBinaryPayloadType.STT_AUDIO_HANDLE)
    settle(proto)

    assert len(stt.calls) == 1 and stt.calls[0] < len(pcm)
    injected = proto.hm_protocol.handle_inject_agent_msg.call_args[0][0]
    assert injected.data["utterances"] == [f"heard {stt.calls[0]}"]
    assert injected.data["lang"] == "fr-FR"


PAUSED = quiet(0.25) + speech(0.8) + quiet(0.3, seed=3) + speech(0.6, seed=4) + quiet(0.3, seed=5)
SPEECH_AGAIN_ENDS = int((0.25 + 0.8 + 0.3 + 0.6) * 2 * RATE)  # byte where the second part of the question ends


def test_speech_again_after_the_pause_discards_the_speculation_and_the_end_gets_its_own(proto, stt):
    board = Board()
    board.upload(proto, PAUSED)
    settle(proto)

    (reply,) = board.replies()
    assert len(stt.calls) == 2, "one speculation at the pause and one at the end were expected"
    shorter, longer = sorted(stt.calls)  # the two run on two threads: their order of arrival is not theirs
    assert shorter < int((0.25 + 0.8 + 0.3) * 2 * RATE)
    assert longer >= SPEECH_AGAIN_ENDS, "the answer does not hold the words said after the pause"
    assert reply.data["transcriptions"][0][0] == f"heard {longer}"
    assert proto._incremental.stats["hits"] == 1


def test_speech_again_after_the_last_speculation_is_transcribed_whole():
    stt = StubSTT()
    proto = make_proto(stt, {"stt_incremental_max_speculations": 1})
    try:
        board = Board()
        board.upload(proto, PAUSED)
        settle(proto)

        (reply,) = board.replies()
        assert stt.calls[-1] == len(PAUSED), "the whole upload was not transcribed after the speech came back"
        assert reply.data["transcriptions"][0][0] == f"heard {len(PAUSED)}"
        assert proto._incremental.stats["speech_again"] == 1
        assert proto._incremental.stats["hits"] == 0
    finally:
        proto.stop_incremental()


def test_a_speculation_that_fails_is_replaced_by_the_whole_transcription(proto, stt):
    stt.fail_calls = {1}
    board = Board()
    pcm = question()
    board.upload(proto, pcm)
    settle(proto)

    (reply,) = board.replies()
    assert reply.data["transcriptions"][0][0] == f"heard {len(pcm)}"
    assert len(stt.calls) == 2
    assert proto._incremental.stats["failed"] == 1
    assert not reply.data.get("error")


def test_the_final_transcription_does_not_wait_behind_a_speculation_it_does_not_use():
    """The speculation runs on its own pool, so a held one never delays the whole upload's transcription."""
    stt = StubSTT()
    proto = make_proto(stt, {"stt_incremental_max_speculations": 1})
    try:
        board = Board()
        real = stt.transcribe

        def slow_speculation(audio, lang=None):
            if len(audio.frame_data) < len(PAUSED):  # the speculation, whichever worker starts first
                time.sleep(1.5)  # it is slow; the whole transcription is not
            return real(audio, lang)

        stt.transcribe = slow_speculation
        started = time.monotonic()
        board.upload(proto, PAUSED)
        settle(proto)
        assert board.replies()[0].data["transcriptions"][0][0] == f"heard {len(PAUSED)}"
        assert time.monotonic() - started < 1.2, "the answer waited for the unused speculation"
    finally:
        proto.stop_incremental()


def test_at_most_the_configured_speculations_start_in_one_upload(stt):
    proto = make_proto(stt, {"stt_incremental_max_speculations": 1})
    try:
        board = Board()
        pcm = quiet(0.25) + speech(0.5) + quiet(0.3, seed=3) + speech(0.5, seed=4) + quiet(0.3, seed=5) \
            + speech(0.5, seed=6) + quiet(0.3, seed=7)
        board.upload(proto, pcm)
        settle(proto)
        assert proto._incremental.stats["speculations"] == 1
        assert board.replies()[0].data["transcriptions"][0][0] == f"heard {len(pcm)}"
    finally:
        proto.stop_incremental()


def test_a_question_with_no_pause_inside_it_is_transcribed_whole_as_before(proto, stt):
    board = Board()
    pcm = quiet(0.25) + speech(1.0)  # cut off while still speaking: no quiet came
    board.upload(proto, pcm)
    settle(proto)
    assert stt.calls == [len(pcm)]
    assert proto._incremental.stats["not_followed"] == 1


# -- aborted and dropped streams ----------------------------------------------------------------------------------

def test_a_stream_dropped_midway_is_forgotten_and_never_answered(proto, stt):
    board = Board()
    pcm = question(1.5)
    board.upload(proto, pcm, upto=len(board.wire(board.frame(pcm))) - 3)  # the last three pieces never come
    assert board.peer in proto._incremental._streams

    proto.callbacks.on_disconnect(board.conn)
    assert board.peer not in proto._incremental._streams
    time.sleep(0.2)
    assert board.replies() == [] and not proto.hm_protocol.handle_inject_agent_msg.called


def test_a_new_upload_after_a_dropped_one_starts_clean(proto, stt):
    board = Board()
    pcm = question(1.0)
    board.upload(proto, pcm, upto=5)
    proto.callbacks.on_disconnect(board.conn)
    # the same peer comes back on a new connection
    board2 = Board()
    board2.upload(proto, pcm)
    settle(proto)
    (reply,) = board2.replies()
    assert reply.data["transcriptions"][0][0].startswith("heard ")
    assert proto._incremental.stats["hits"] == 1


def test_an_upload_the_hub_refuses_is_never_sent_to_the_recogniser(proto, stt):
    board = Board()
    pcm = question()
    proto.hm_protocol.policy_chain.review_binary.side_effect = lambda payload, client: Verdict.deny("blocked", "no")
    board.upload(proto, pcm, upto=15)  # the audio has gone quiet; the hub would refuse the whole message
    time.sleep(0.2)
    assert stt.calls == [], "the recogniser heard audio the hub refuses"
    assert proto.hm_protocol.policy_chain.review_binary.call_count == 1
    assert proto._incremental.stats["refused"] == 1 and proto._incremental.stats["speculations"] == 0


def test_the_hub_is_asked_once_and_about_the_audio_that_is_about_to_be_transcribed(proto, stt):
    board = Board()
    pcm = question()
    board.upload(proto, pcm)
    settle(proto)
    review = proto.hm_protocol.policy_chain.review_binary
    assert review.call_count == 1
    audio, client = review.call_args[0]
    assert client is board.conn and audio == pcm[:len(audio)] and len(audio) == stt.calls[0]


def test_a_hub_without_an_admission_chain_is_not_followed(proto, stt):
    del proto.hm_protocol.policy_chain
    board = Board()
    pcm = question()
    board.upload(proto, pcm)
    settle(proto)
    assert stt.calls == [len(pcm)] and proto._incremental.stats["refused"] == 1


def test_an_upload_the_policy_refused_does_not_leak_into_the_next_one(proto, stt):
    board = Board().join(proto)
    pcm = question()
    pieces = board.wire(board.frame(pcm))
    proto.hm_protocol.policy_chain.review_binary.side_effect = lambda payload, client: Verdict.deny("blocked", "no")
    for raw in pieces:
        board.conn.decode(raw)  # complete, but handle_stt_* is never called (denied)
    assert board.peer in proto._incremental._streams
    proto.hm_protocol.policy_chain.review_binary.side_effect = lambda payload, client: Verdict.allow()
    board.upload(proto, question(0.8))
    settle(proto)
    (reply,) = board.replies()
    assert len(stt.calls) == 1, "only the new upload was transcribed"
    assert reply.data["transcriptions"][0][0] == f"heard {stt.calls[-1]}"


def test_a_connection_of_another_hub_is_not_followed(proto, stt):
    other = make_proto(StubSTT(), {"stt_incremental": False})
    board = Board()
    pcm = question()
    board.upload(other, pcm)  # the tap is process wide: it sees this connection too
    other._stt_worker().join()
    assert proto._incremental.stats["streams"] == 0 and proto._incremental.stats["speculations"] == 0
    assert stt.calls == []


# -- not followed -------------------------------------------------------------------------------------------------

def test_other_binary_messages_and_other_formats_are_not_followed(proto, stt):
    board = Board()
    board.upload(proto, question(), bin_type=HiveMindBinaryPayloadType.RAW_AUDIO)
    assert board.peer not in proto._incremental._streams
    board.upload(proto, question(), metadata={"lang": "fr-FR", "sample_rate": 8000, "sample_width": 2})
    assert board.peer not in proto._incremental._streams
    assert proto._incremental.stats["speculations"] == 0


def test_a_question_whose_language_differs_from_the_header_is_transcribed_whole(proto, stt):
    board = Board()
    pcm = question()
    board.join(proto)
    out = board.wire(board.frame(pcm, lang="fr-FR"))
    for raw in out[:-1]:
        board.conn.decode(raw)
    message = board.conn.decode(out[-1])
    proto.handle_stt_transcribe_request(message.payload, 16000, 2, "de-DE", board.conn)
    settle(proto)
    assert stt.calls[-1] == len(pcm)


def test_it_is_off_unless_asked_for(stt):
    original = HiveMindClientConnection.decode
    agent = MagicMock()
    agent.bus = __import__("ovos_utils.fakebus", fromlist=["FakeBus"]).FakeBus()
    proto = AudioBinaryProtocol(agent_protocol=agent,
                                plugins=PluginOptions(wakeword="d", tts=MagicMock(), stt=stt, vad=MagicMock()),
                                config={"hotwords": {"d": {"module": "stub"}}})
    proto.hm_protocol = MagicMock()
    assert proto._incremental is None
    assert HiveMindClientConnection.decode is original
    board = Board()
    board.upload(proto, question())
    settle(proto)
    assert stt.calls == [len(question())] or len(stt.calls) == 1


def test_audio_transformers_switch_it_off(stt):
    agent = MagicMock()
    agent.bus = __import__("ovos_utils.fakebus", fromlist=["FakeBus"]).FakeBus()
    transformers = MagicMock()
    transformers.plugins = {"language-detector": object()}
    proto = AudioBinaryProtocol(agent_protocol=agent, audio_transformers=transformers,
                                plugins=PluginOptions(wakeword="d", tts=MagicMock(), stt=stt, vad=MagicMock()),
                                config={"hotwords": {"d": {"module": "stub"}}, "stt_incremental": True})
    assert proto._incremental is None


def test_the_tap_is_installed_once_and_removed_with_the_last_engine():
    original = HiveMindClientConnection.decode
    a, b = IncrementalSTT(lambda *x: None), IncrementalSTT(lambda *x: None)
    incremental.install_tap(a)
    tapped = HiveMindClientConnection.decode
    incremental.install_tap(b)
    assert HiveMindClientConnection.decode is tapped is not original
    incremental.remove_tap(a)
    assert HiveMindClientConnection.decode is tapped
    incremental.remove_tap(b)
    assert HiveMindClientConnection.decode is original


def test_a_failure_in_the_tap_never_fails_the_connection(proto, stt, monkeypatch):
    board = Board()

    def boom(*a, **k):
        raise RuntimeError("bug in the engine")

    monkeypatch.setattr(proto._incremental, "on_partial", boom)
    pcm = question()
    message = board.upload(proto, pcm)
    settle(proto)
    assert message is not None, "the upload no longer reached the handler"
    assert stt.calls == [len(pcm)], "it was not transcribed whole"
    assert board.replies()[0].data["transcriptions"][0][0] == f"heard {len(pcm)}"


# -- with the TTS prefetch ----------------------------------------------------------------------------------------

def test_a_question_is_answered_while_a_synthesis_is_held_and_does_not_start_one(cache_dir, stt):
    tts = CountingTTS(cache_dir)
    tts.gate.clear()  # the reply's synthesis is running and held
    board = Client()
    proto = make_proto(stt, tts=tts, config={"tts_prefetch": True})
    proto.hm_protocol.clients = {board.peer: board}
    try:
        proto.agent_protocol.bus.emit(reply_speak())
        wait_for(lambda: len(tts.calls) == 1)

        listener = Board(name="Zoé Bérubé's Mini")
        pcm = question()
        listener.upload(proto, pcm)
        settle(proto)

        assert listener.replies(), "the question waited for the synthesis"
        assert len(stt.calls) == 1 and stt.calls[0] < len(pcm)
        assert len(tts.calls) == 1, "the question started a synthesis"
    finally:
        tts.gate.set()
        proto.stop_incremental()


def test_a_synthesis_is_not_delayed_by_speculations(cache_dir, stt):
    """Speculations run on their own threads: they never queue behind, or in front of, a synthesis."""
    stt.gate.clear()  # the speculation is held open
    tts = CountingTTS(cache_dir)
    board = Client()
    proto = make_proto(stt, tts=tts, config={"tts_prefetch": True})
    proto.hm_protocol.clients = {board.peer: board}
    try:
        listener = Board()
        listener.upload(proto, question(), upto=15)  # the audio has gone quiet: a speculation runs, held
        wait_for(lambda: len(stt.calls) == 1, 3.0)
        proto.agent_protocol.bus.emit(reply_speak())
        wait_for(lambda: len(tts.calls) == 1, 3.0)
    finally:
        stt.gate.set()
        proto.stop_incremental()


# -- the rule that accepts a speculation, on its own ----------------------------------------------------------------

def engine_with_speculation():
    """An engine that has seen a question's audio go quiet and started one speculation on it."""
    calls: list = []
    engine = IncrementalSTT(lambda audio, sr, sw, lang: calls.append(len(audio)) or "text")
    prefix = quiet(0.25) + speech(1.0) + quiet(0.3, seed=3)
    engine.on_partial("peer", Board.frame(prefix))
    assert engine.stats["speculations"] == 1, "the quiet did not start a speculation"
    engine._streams["peer"].specs[0].future.result(5)
    return engine, prefix


def test_only_quiet_after_the_speculated_audio_accepts_it():
    engine, prefix = engine_with_speculation()
    spec_len = len(engine._streams["peer"].specs[0].audio)
    spec = engine.take("peer", prefix + quiet(0.2, seed=4), "fr-FR")
    assert spec is not None and len(spec.audio) == spec_len


def test_speech_in_the_last_chunk_rejects_it():
    """The last chunk is not seen by the tracker (it arrives with the message): it is judged on its own."""
    engine, prefix = engine_with_speculation()
    assert engine.take("peer", prefix + quiet(0.05, seed=4) + speech(0.1, seed=5), "fr-FR") is None
    assert engine.stats["speech_again"] == 1


def test_a_tail_longer_than_the_limit_rejects_it():
    engine, prefix = engine_with_speculation()
    assert engine.take("peer", prefix + quiet(0.8, seed=4), "fr-FR") is None


def test_audio_that_is_not_the_speculated_audio_rejects_it():
    engine, prefix = engine_with_speculation()
    other = bytes([prefix[0] ^ 1]) + prefix[1:]
    assert engine.take("peer", other + quiet(0.1, seed=4), "fr-FR") is None


def test_a_speculation_is_never_given_half_a_sample(proto, stt):
    """The header can leave the audio an odd number of bytes into a 3200-byte chunk."""
    for lang in ("fr-FR", "fr-F", "sl"):
        board = Board(name=f"Mini {lang}")
        board.upload(proto, question(), lang=lang)
    settle(proto)
    assert stt.calls and all(n % 2 == 0 for n in stt.calls)


# -- which questions are followed, and when to stop ---------------------------------------------------------------

@pytest.mark.parametrize("config, lang, followed", [
    ({"stt_incremental_langs": ["fr", "en"]}, "fr-FR", True),
    ({"stt_incremental_langs": ["fr", "en"]}, "fr_CA", True),
    ({"stt_incremental_langs": ["fr", "en"]}, "EN-us", True),
    ({"stt_incremental_langs": ["fr", "en"]}, "uk-UA", False),
    ({"stt_incremental_langs": ["fr", "en"]}, "et-EE", False),
    ({"stt_incremental_langs": "de, sv"}, "sv-SE", True),
    ({"stt_incremental_langs": "de, sv"}, "fr-FR", False),
    ({"stt_incremental_langs": "*"}, "uk-UA", True),
    ({"stt_incremental_langs": ["fr", "*"]}, "et-EE", True),
])
def test_only_the_languages_on_the_list_are_followed(config, lang, followed):
    stt = StubSTT()
    proto = make_proto(stt, config)
    try:
        board = Board()
        pcm = question()
        board.upload(proto, pcm, lang=lang)
        settle(proto)
        (reply,) = board.replies()
        if followed:
            assert stt.calls[0] < len(pcm) and proto._incremental.stats["hits"] == 1
        else:
            assert stt.calls == [len(pcm)], "a language that is not on the list was transcribed early"
            assert proto._incremental.stats["language_off"] == 1 and proto._incremental.stats["hits"] == 0
        assert reply.data["transcriptions"][0][0] == f"heard {stt.calls[-1]}"
    finally:
        proto.stop_incremental()


def test_with_a_list_a_stream_that_names_no_language_is_not_followed():
    stt = StubSTT()
    proto = make_proto(stt, {"stt_incremental_langs": ["fr"]})
    try:
        board = Board()
        pcm = question()
        board.upload(proto, pcm, metadata={"sample_rate": 16000, "sample_width": 2})
        settle(proto)
        assert stt.calls == [len(pcm)]
    finally:
        proto.stop_incremental()


def test_a_speculation_that_hears_nothing_is_replaced_by_the_whole_transcription(stt):
    stt.empty_calls = {1}
    proto = make_proto(stt)
    try:
        board = Board()
        pcm = question()
        board.upload(proto, pcm)
        settle(proto)
        assert board.replies()[0].data["transcriptions"][0][0] == f"heard {len(pcm)}"
        assert proto._incremental.stats["empty"] == 1
        assert proto._incremental.stats["hits"] == 0, "a speculation that was not used counted as a hit"
    finally:
        proto.stop_incremental()


def test_the_end_of_an_upload_stops_waiting_for_a_slow_speculation_and_transcribes_whole(stt):
    stt.slow_calls = {1: 1.5}
    proto = make_proto(stt, {"stt_incremental_wait_ms": 150, "stt_incremental_slow_ms": 10_000})
    try:
        board = Board()
        pcm = question()
        started = time.monotonic()
        board.upload(proto, pcm)
        settle(proto)
        assert time.monotonic() - started < 1.0, "the answer waited for the slow speculation"
        assert board.replies()[0].data["transcriptions"][0][0] == f"heard {len(pcm)}"
        assert proto._incremental.stats["failed"] == 1

        # the speculation is still running, and the next upload is not sent to the slow recogniser
        board.upload(proto, pcm)
        settle(proto)
        assert len(stt.calls) == 3 and stt.calls[-1] == len(pcm)
        assert proto._incremental.stats["backed_off"] >= 1
    finally:
        proto.stop_incremental()


def test_a_slow_recogniser_switches_speculations_off_for_a_while(stt):
    stt.slow_calls = {1: 0.15}
    proto = make_proto(stt, {"stt_incremental_slow_ms": 50, "stt_incremental_cooldown_s": 0.6})
    try:
        board = Board()
        pcm = question()
        board.upload(proto, pcm)
        settle(proto)
        assert proto._incremental.stats["hits"] == 1  # the slow speculation still answered that turn

        board.upload(proto, pcm)
        settle(proto)
        assert stt.calls[-1] == len(pcm), "a speculation started while the recogniser was backing off"
        assert proto._incremental.stats["backed_off"] >= 1

        time.sleep(0.7)
        board.upload(proto, pcm)
        settle(proto)
        assert stt.calls[-1] < len(pcm), "speculations did not come back after the cool-down"
    finally:
        proto.stop_incremental()


def test_a_failing_recogniser_switches_speculations_off_too(stt):
    stt.fail_calls = {1}
    proto = make_proto(stt, {"stt_incremental_cooldown_s": 30})
    try:
        board = Board()
        pcm = question()
        board.upload(proto, pcm)
        settle(proto)
        board.upload(proto, pcm)
        settle(proto)
        assert len(stt.calls) == 3 and stt.calls[2] == len(pcm), "a second speculation started right after a failure"
    finally:
        proto.stop_incremental()


def test_a_short_question_does_not_start_a_speculation_when_the_minimum_is_longer(stt):
    proto = make_proto(stt, {"stt_incremental_min_audio_ms": 5000})
    try:
        board = Board()
        pcm = question()
        board.upload(proto, pcm)
        settle(proto)
        assert stt.calls == [len(pcm)] and proto._incremental.stats["speculations"] == 0
    finally:
        proto.stop_incremental()


def test_the_language_list_can_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("HIVEMIND_AUDIO_STT_INCREMENTAL_LANGS", "fr, de")
    stt = StubSTT()
    proto = make_proto(stt, {"stt_incremental_langs": None})
    try:
        assert proto._incremental.langs == frozenset({"fr", "de"})
        board = Board()
        pcm = question()
        board.upload(proto, pcm, lang="uk-UA")
        settle(proto)
        assert stt.calls == [len(pcm)]
    finally:
        proto.stop_incremental()


@pytest.mark.parametrize("lang, followed", [("en-US", True), ("fr-FR", True), ("de-DE", True), ("ru-RU", False), ("et-EE", False)])
def test_without_a_list_only_the_proven_languages_are_followed(lang, followed):
    assert set(incremental.PROVEN_LANGS) >= {"en", "fr", "de"} and not set(incremental.PROVEN_LANGS) & {"ru", "et"}
    stt = StubSTT()
    proto = make_proto(stt, {"stt_incremental_langs": None})
    try:
        board = Board()
        pcm = question()
        board.upload(proto, pcm, lang=lang)
        settle(proto)
        assert (stt.calls[0] < len(pcm)) is followed
    finally:
        proto.stop_incremental()


def test_by_default_a_question_shorter_than_a_second_is_transcribed_whole(stt):
    proto = make_proto(stt)
    try:
        board = Board()
        short = quiet(0.2) + speech(0.4) + quiet(0.30, seed=3)  # 0.6 s of audio before its quiet starts
        board.upload(proto, short)
        settle(proto)
        assert stt.calls == [len(short)] and proto._incremental.stats["speculations"] == 0
        assert incremental.DEFAULT_MIN_AUDIO_MS == 1000
    finally:
        proto.stop_incremental()


def test_after_an_empty_speculation_the_upload_is_transcribed_whole_only_once(stt):
    stt.empty_calls = {1}
    stt.fail_calls = {2}  # the whole transcription fails
    proto = make_proto(stt)
    try:
        board = Board()
        board.upload(proto, question())
        settle(proto)
        assert len(stt.calls) == 2, "the failing whole transcription was tried a second time"
        (reply,) = board.replies()
        assert reply.data.get("error") == "stt_failed" and not reply.data["transcriptions"]
    finally:
        proto.stop_incremental()


def test_a_question_that_was_queued_is_not_injected_after_its_client_disconnected(stt):
    stt.gate.clear()
    proto = make_proto(stt)
    try:
        board = Board()
        board.upload(proto, question(), bin_type=HiveMindBinaryPayloadType.STT_AUDIO_HANDLE)
        board.conn.disconnected = True  # hivemind-core sets this before it calls the disconnect callback
        stt.gate.set()
        settle(proto)
        proto.hm_protocol.handle_inject_agent_msg.assert_not_called()
        assert not board.sent, "a closed connection got an answer"
    finally:
        stt.gate.set()
        proto.stop_incremental()


def test_an_upload_too_long_to_follow_is_dropped_once_and_not_copied_again(stt, monkeypatch):
    monkeypatch.setattr(incremental, "MAX_STREAM_BYTES", 40_000)  # 1.25 s
    proto = make_proto(stt)
    try:
        board = Board()
        pcm = question(3.0)
        board.upload(proto, pcm, upto=20)
        engine = proto._incremental
        stream = engine._streams[board.peer]
        assert stream.ignored and len(stream.audio) == 0, "the audio of a stream that is too long is kept"
        assert engine.stats["streams"] == 1, "every later chunk of the upload started a new stream"
        board2 = Board()  # the first connection still holds a half upload
        board2.upload(proto, pcm)
        settle(proto)
        assert stt.calls == [len(pcm)] and engine.stats["streams"] == 2
    finally:
        proto.stop_incremental()
