"""Unit tests for the helpers and the hold of ``early_skill`` (``hivemind_audio_binary_protocol.early``).

The end-to-end behaviour (a real hub, a satellite, a stand-in for ovos-core) is in ``tests/e2e/test_early_skill.py``.
Sentences are made up; the names in them are not real people.
"""
from unittest.mock import MagicMock

import pytest
from hivemind_bus_client.message import HiveMessage, HiveMessageType
from ovos_bus_client.message import Message

from hivemind_audio_binary_protocol import early
from hivemind_audio_binary_protocol.early import (EARLY_ID_PREFIX, EarlyTurns, fingerprint, normalize_text,
                                                  strip_wake_word, text_hash)

CONTEXT = {"request_id": "ask-1", "thalovant_request_id": "ask-1",
           "session": {"session_id": "mini", "lang": "fr-CA", "request_id": "ask-1"},
           "location": {"city": {"name": "Saint-Zoé"}}, "system_unit": "metric"}


@pytest.fixture
def turns():
    engine = EarlyTurns(lambda: None, ["thalovant-skill-date-time.thalovant:*", "thalovant-skill-weather.thalovant"])
    yield engine
    engine.shutdown()


def test_text_hash_ignores_case_accent_form_punctuation_and_spacing():
    assert text_hash("Quelle heure est-il ?") == text_hash("  quelle   heure est-il")
    assert text_hash("Zoé Bérubé") == text_hash("Zoé Bérubé".upper())
    assert text_hash("what time is it") != text_hash("what time is it in Montréal")


def test_normalize_text_keeps_inner_punctuation():
    assert normalize_text("Il est 3 h 45, Zoé.") == "il est 3 h 45, zoé"


@pytest.mark.parametrize("heard,expected", [
    ("Thalovant, what time is it", "what time is it"),
    ("thalovant what time is it", "what time is it"),
    ("Thalovant?", ""),
    ("what time is it", "what time is it"),
    ("Thalovants are rare birds", "Thalovants are rare birds"),
])
def test_strip_wake_word(heard, expected):
    assert strip_wake_word(heard, ["thalovant"]) == expected


def test_strip_wake_word_without_words_changes_nothing():
    assert strip_wake_word("Thalovant, what time is it", []) == "Thalovant, what time is it"


def test_fingerprint_changes_with_words_language_and_context_but_not_request_ids():
    base = fingerprint("what time is it", "fr-CA", CONTEXT)
    other_ids = {**CONTEXT, "request_id": "ask-9", "thalovant_request_id": "ask-9",
                 "session": {**CONTEXT["session"], "request_id": "ask-9"}}
    assert fingerprint("What time is it?", "fr-CA", other_ids) == base
    assert fingerprint("what time is it", "en-US", CONTEXT) != base
    assert fingerprint("what time is it", "fr-CA", {**CONTEXT, "system_unit": "imperial"}) != base
    assert fingerprint("what time is it", "fr-CA", {**CONTEXT, "location": {"city": {"name": "Rivière-Zoé"}}}) != base
    assert fingerprint("what time is it", "fr-CA", {**CONTEXT, "stt_lang": "en"}) != base


def test_fingerprint_ignores_what_the_hub_writes():
    hub = {**CONTEXT, "peer": "p", "source": "p", "destination": ["audio"], "utterance_id": "u"}
    assert fingerprint("x", None, hub) == fingerprint("x", None, CONTEXT)


@pytest.mark.parametrize("intent,allowed", [
    ({"intent_name": "thalovant-skill-date-time.thalovant:time.current.intent",
      "skill_id": "thalovant-skill-date-time.thalovant"}, True),
    ({"intent_name": "thalovant-skill-weather.thalovant:current.weather.intent",
      "skill_id": "thalovant-skill-weather.thalovant"}, True),
    ({"intent_name": "thalovant-skill-timer.thalovant:timer.set.intent",
      "skill_id": "thalovant-skill-timer.thalovant"}, False),
    ({"intent_name": "thalovant-skill-home.thalovant:lights.on.intent", "skill_id": "thalovant-skill-home.thalovant"},
     False),
    ({"intent_name": "", "skill_id": ""}, False),
    ({}, False),
])
def test_only_listed_intents_are_allowed(turns, intent, allowed):
    assert turns.is_allowed(intent) is allowed


def test_a_skill_id_pattern_without_a_star_matches_the_whole_skill_only():
    engine = EarlyTurns(lambda: None, ["thalovant-skill-weather.thalovant"])
    try:
        assert engine.is_allowed({"intent_name": "thalovant-skill-weather.thalovant:x", "skill_id": "thalovant-skill-weather.thalovant"})
        assert not engine.is_allowed({"intent_name": "thalovant-skill-weather-plus.thalovant:x",
                                      "skill_id": "thalovant-skill-weather-plus.thalovant"})
    finally:
        engine.shutdown()


def test_nothing_is_started_with_an_empty_allow_list():
    engine = EarlyTurns(lambda: MagicMock(), [])
    try:
        client = MagicMock(peer="p")
        engine.note_ask(client, Message("recognizer_loop:utterance", {"utterances": ["a"]}, dict(CONTEXT)))
        assert engine.start(client, "what time is it") is None
        assert engine.stats["started"] == 0
    finally:
        engine.shutdown()


def test_no_context_means_no_early_run(turns):
    hm = MagicMock()
    turns._hm_getter = lambda: hm
    assert turns.start(MagicMock(peer="p"), "what time is it") is None
    assert turns.stats["no_context"] == 1


def _hold(turns, state, rid="early-1", peer="p"):
    run = early.EarlyRun(id=rid, peer=peer, client=MagicMock(peer=peer), text_hash="h", fingerprint="f", state=state)
    turns._by_id[rid] = run
    turns._by_peer[peer] = run
    return run


def _bus_message(rid, msg_type="speak", peer="p"):
    return HiveMessage(HiveMessageType.BUS, payload=Message(msg_type, {"utterance": "x"}, {"request_id": rid,
                                                                                         "destination": [peer]}))


def test_the_hold_takes_only_early_requests(turns):
    run = _hold(turns, early.RUNNING)
    client = MagicMock(peer="p")
    assert turns.intercept(client, _bus_message("early-1")) is True
    assert len(run.held) == 1
    assert turns.intercept(client, _bus_message("ask-7")) is False
    assert turns.intercept(client, _bus_message(None)) is False
    assert turns.intercept(client, HiveMessage(HiveMessageType.BINARY, payload=b"RIFF")) is False


def test_a_dropped_runs_late_message_is_swallowed(turns):
    run = _hold(turns, early.RUNNING)
    turns._kill(run, "test")
    assert run.held == []
    assert turns.intercept(MagicMock(peer="p"), _bus_message("early-1")) is True
    assert turns.stats["dropped_messages"] == 1


def test_too_many_held_messages_drop_the_run(turns):
    turns.max_held = 2
    run = _hold(turns, early.RUNNING)
    client = MagicMock(peer="p")
    for _ in range(3):
        assert turns.intercept(client, _bus_message("early-1")) is True
    assert run.state == early.DEAD
    assert turns.stats["overflow"] == 1
    assert run.held == []


def test_a_policy_refusal_of_the_early_injection_is_not_sent(turns):
    run = _hold(turns, early.RUNNING)
    early._local.peer = "p"
    try:
        refusal = HiveMessage(HiveMessageType.BUS, payload=Message("hive.policy.denied", {"code": "intent_quota_exceeded"}))
        assert turns.intercept(MagicMock(peer="p"), refusal) is True
        assert run.denied is True
        # another connection's refusal, on this thread, is not ours to swallow
        assert turns.intercept(MagicMock(peer="other"), refusal) is False
    finally:
        early._local.peer = None


def test_a_refusal_outside_an_early_injection_is_sent(turns):
    _hold(turns, early.RUNNING)
    refusal = HiveMessage(HiveMessageType.BUS, payload=Message("hive.policy.denied", {"code": "x"}))
    assert turns.intercept(MagicMock(peer="p"), refusal) is False


def test_adopt_refuses_a_run_that_is_not_running(turns):
    run = _hold(turns, early.PROBING)
    client = MagicMock(peer="p")
    ask = Message("recognizer_loop:utterance", {"utterances": ["a"], "lang": "en"}, dict(CONTEXT))
    assert turns.adopt(client, ask) is False
    assert run.state == early.DEAD


def test_the_send_hold_is_removed_with_the_last_engine():
    from hivemind_core.protocol import HiveMindClientConnection
    original = early._send_original
    engine = EarlyTurns(lambda: None, [])
    assert HiveMindClientConnection.send is early._tapped_send
    engine.shutdown()
    assert HiveMindClientConnection.send is original
