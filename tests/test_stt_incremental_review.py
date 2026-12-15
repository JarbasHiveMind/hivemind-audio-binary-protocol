"""Review findings on the incremental STT: the rules that were wrong or missing, each with the case that shows it.

The audio is noise made by ``tests.test_stt_incremental``; no speech, no real names.
"""
import struct
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock

from hivemind_core.protocol import HiveMindClientConnection

from hivemind_audio_binary_protocol import incremental
from hivemind_audio_binary_protocol.asr_handler import ASRHandler
from hivemind_audio_binary_protocol.incremental import (FRAME_BYTES, IncrementalSTT, QuietTracker, Speculation)
from tests.test_asr_handler import Host
from tests.test_stt_incremental import Board, quiet, speech
from tests.test_stt_off_transport import PCM, HeldSTT

#: Frame aligned (20 ms): 240 ms of room, a second of speech, 300 ms of quiet.
FIRST = quiet(0.24) + speech(1.0) + quiet(0.30, seed=3)


def _engine(admit=None):
    return IncrementalSTT(lambda audio, sr, sw, lang: "text", admit=admit)


# -- the hub's admission is asked before every speculation -----------------------------------------------------------

def _second_pause(engine, client):
    """The person speaks again (the tracker sees it), then pauses again."""
    again = FIRST + speech(0.5, seed=4)
    engine.on_partial("peer", Board.frame(again), client)
    engine.on_partial("peer", Board.frame(again + quiet(0.3, seed=5)), client)


def test_admission_is_asked_again_before_the_second_speculation():
    answers = iter([True, False])  # the client's rights are withdrawn between the two pauses
    asked: list = []

    def admit(client, audio):
        asked.append(len(audio))
        return next(answers)

    engine = _engine(admit)
    client = object()
    engine.on_partial("peer", Board.frame(FIRST), client)
    assert engine.stats["speculations"] == 1
    _second_pause(engine, client)
    assert len(asked) == 2 and asked[1] > asked[0]
    assert engine.stats["speculations"] == 1, "audio the hub no longer admits was sent to the recogniser"
    assert engine.stats["refused"] == 1


def test_an_admitted_stream_goes_on_speculating():
    asked: list = []
    engine = _engine(lambda client, audio: asked.append(1) or True)
    client = object()
    engine.on_partial("peer", Board.frame(FIRST), client)
    _second_pause(engine, client)
    assert engine.stats["speculations"] == 2 and len(asked) == 2


# -- the tail after a speculation: only quiet --------------------------------------------------------------------------

def _speculated():
    engine = _engine()
    engine.on_partial("peer", Board.frame(FIRST))
    assert engine.stats["speculations"] == 1 and len(engine._streams["peer"].specs[0].audio) % FRAME_BYTES == 0
    return engine


def test_one_loud_frame_after_a_frame_aligned_speculation_rejects_it():
    engine = _speculated()
    loud = speech(0.02, seed=6)
    assert len(loud) == FRAME_BYTES
    engine.on_partial("peer", Board.frame(FIRST + loud))  # the tracker sees it
    assert engine.take("peer", FIRST + loud, "fr-FR") is None
    assert engine.stats["speech_again"] == 1


def test_a_quiet_tail_the_tracker_saw_is_still_accepted():
    engine = _speculated()
    tail = quiet(0.1, seed=7)
    engine.on_partial("peer", Board.frame(FIRST + tail))
    assert engine.take("peer", FIRST + tail + quiet(0.04, seed=8), "fr-FR") is not None


def test_a_stray_loud_sample_at_the_end_is_not_quiet_and_a_quiet_one_is():
    tracker = QuietTracker()
    tracker.feed(FIRST)
    assert tracker.is_quiet(struct.pack("<h", 30))
    assert not tracker.is_quiet(struct.pack("<h", 20000))


def test_the_tracker_says_where_the_last_loud_window_ended():
    tracker = QuietTracker()
    tracker.feed(quiet(0.24) + speech(0.5) + quiet(0.3, seed=3))
    quiet_end = tracker.loud_end
    assert 0 < quiet_end <= len(quiet(0.24) + speech(0.5)) + 2 * FRAME_BYTES
    tracker.feed(speech(0.02, seed=6))
    assert tracker.loud_end > quiet_end


# -- the tap -----------------------------------------------------------------------------------------------------------

def test_a_decode_that_started_before_remove_tap_still_has_its_decoder(monkeypatch):
    monkeypatch.setattr(HiveMindClientConnection, "decode", lambda self, payload: ("decoded", payload))
    original = HiveMindClientConnection.decode
    engine = _engine()
    incremental.install_tap(engine)
    wrapper = HiveMindClientConnection.decode  # what a receiver already holds
    assert wrapper is not original
    incremental.remove_tap(engine)
    assert HiveMindClientConnection.decode is original
    assert wrapper(SimpleNamespace(peer="Mini"), b"chunk") == ("decoded", b"chunk")


# -- a queued request whose engine was stopped -------------------------------------------------------------------------

def test_a_queued_request_with_a_speculation_is_transcribed_whole_after_stop_incremental():
    host = Host(HeldSTT())
    handler = ASRHandler(host)
    spec = Speculation(b"", Future())  # a speculation that was taken before the engine stopped
    assert handler.incremental is None
    tx, lang, _ = handler.transcription_of(PCM, 16000, 2, "fr-fr", spec)
    assert tx == [("words 1", 1.0)] and lang == "fr-fr"


def test_stopping_the_engine_while_a_job_waits_is_answered_whole():
    host = Host(HeldSTT())
    host.config = {}
    host.audio_transformers = SimpleNamespace(plugins=[])
    host.owns_connection = lambda client: True
    host.admit_binary = lambda client, audio: True
    handler = ASRHandler(host)
    handler.start_incremental()
    spec = Speculation(PCM, Future())
    handler.stop_incremental()
    tx, _, _ = handler.transcription_of(PCM, 16000, 2, "fr-fr", spec)
    assert tx == [("words 1", 1.0)]
