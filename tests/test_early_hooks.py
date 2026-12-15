"""``early_skill`` rides the two hooks of ``ASRHandler`` that ``AudioBinaryProtocol`` sets.

``on_transcribe_request`` puts the adoption check in front of the hub's injection before the question a request
leads to can arrive; ``on_transcribed`` starts the early run once the words are away. Names in the sentences are made up.
"""
from unittest.mock import MagicMock

from hivemind_audio_binary_protocol.early import EarlyTurns
from tests.test_stt_off_transport import PCM, HeldSTT, bus_replies, make_client, make_protocol


def protocol_with_early(stt: HeldSTT):
    proto = make_protocol(stt)
    hub = MagicMock()
    proto.hm_protocol = hub
    proto._early = EarlyTurns(lambda: hub, ["thalovant-skill-date-time.thalovant:*"])
    return proto, hub


def test_the_adoption_check_is_in_place_before_the_stt_runs():
    stt = HeldSTT()
    stt.gate.clear()
    proto, hub = protocol_with_early(stt)
    try:
        original = hub.handle_inject_agent_msg
        proto.handle_stt_transcribe_request(PCM, 16000, 2, "fr-fr", make_client())
        assert hub.handle_inject_agent_msg != original, "the injection was not wrapped when the request came in"
        assert hub.handle_inject_agent_msg == proto._early._inject_wrapper
    finally:
        stt.gate.set()
        proto._stt_worker().join()
        proto._early.shutdown()


def test_the_early_run_starts_on_the_words_after_they_are_sent():
    stt = HeldSTT()
    proto, _ = protocol_with_early(stt)
    board = make_client()
    seen = []
    proto._early.start = lambda client, words: seen.append((client, words, len(bus_replies(
        board, "recognizer_loop:transcribe.response"))))
    proto.handle_stt_transcribe_request(PCM, 16000, 2, "fr-fr", board)
    proto._stt_worker().join()
    assert seen == [(board, "words 1", 1)]  # started with the first transcription, after the reply left
    proto._early.shutdown()


def test_a_handle_request_and_a_protocol_without_early_do_not_touch_it():
    stt = HeldSTT()
    proto, hub = protocol_with_early(stt)
    original = hub.handle_inject_agent_msg
    proto._early.start = MagicMock()
    proto.handle_stt_handle_request(PCM, 16000, 2, "fr-fr", make_client())
    proto._stt_worker().join()
    assert hub.handle_inject_agent_msg is original and not proto._early.start.called
    proto._early.shutdown()
    proto._early = None
    proto.handle_stt_transcribe_request(PCM, 16000, 2, "fr-fr", make_client())  # no early: plain transcription
    proto._stt_worker().join()
