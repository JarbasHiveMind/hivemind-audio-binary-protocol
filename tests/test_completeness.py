"""``completeness``: when the words read as a complete request (``release_on_complete``), and the flag it adds to the
transcription answer. The cut-off cases come from ``docs/release.md``: what a question looks like after a pause
inside it. The names are made up."""
import pytest
from hivemind_bus_client.message import HiveMessageType

from hivemind_audio_binary_protocol.asr_handler import ASRHandler
from hivemind_audio_binary_protocol.completeness import (MEASURED_LANGS, STOPWORDS, ReleasePolicy, Verdict, is_complete,
                                                         language_of, supported)
from tests.test_stt_off_transport import PCM, bus_replies, make_client


@pytest.fixture(autouse=True)
def no_release_environment(monkeypatch):
    """A variable exported in the shell must not decide what a test with its own config sees."""
    monkeypatch.delenv("HIVEMIND_AUDIO_RELEASE_ON_COMPLETE", raising=False)
    monkeypatch.delenv("HIVEMIND_AUDIO_RELEASE_LANGS", raising=False)


@pytest.mark.parametrize("text,lang", [
    ("What time is it?", "en-US"),
    ("Please turn off the lights in the living room.", "en"),
    ("Remind me to call Zoé Bérubé tomorrow afternoon.", "en"),
    ("Quelle heure est-il ?", "fr-FR"),
    ("Allume la lumière de la cuisine.", "fr-CA"),
    ("Wie wird das Wetter morgen?", "de-DE"),
    ("¿Qué hora es?", "es"),
    ("Che ore sono?", "it"),
    ("Hoe laat is het?", "nl"),
    ("Która jest godzina?", "pl"),
    ("Который час?", "ru"),
    ("明天天气怎么样？", "zh"),
    ("電気をつけて。", "ja"),
    ("지금 몇 시예요?", "ko"),
    ("كم الساعة الآن؟", "ar"),
    ("What time is it? ", "en"),         # trailing space
    ('She said "turn on the lights."', "en"),  # a closing quote after the final mark
])
def test_a_complete_request_is_complete(text: str, lang: str) -> None:
    assert is_complete(text, lang) == Verdict(True, "complete")


@pytest.mark.parametrize("text,lang,reason", [
    # a question cut at a pause: the ASR may end it with a mark, but its last word cannot end a request
    ("What is the weather in.", "en", "trailing_function_word"),
    ("Tomorrow it will be.", "en", "trailing_function_word"),
    ("Turn on the fan and.", "en", "trailing_function_word"),
    ("Remind me to.", "en", "trailing_function_word"),
    ("Quelle heure est.", "fr", "trailing_function_word"),
    ("Allume la lumière de l'.", "fr", "trailing_function_word"),
    ("Wie viel kostet der.", "de", "trailing_function_word"),
    ("¿Cuál es el clima en?", "es", "trailing_function_word"),
    ("Qual é a previsão para?", "pt", "trailing_function_word"),
    ("リビングの電気を。", "ja", "trailing_function_word"),
    # no mark: a person still talking
    ("What is the weather in", "en", "no_terminal"),
    ("quelle heure est", "fr", "no_terminal"),
    ("Turn on the lights,", "en", "no_terminal"),
    # a voice trailing off
    ("Turn on the lights...", "en", "ellipsis"),
    ("Turn on the lights…", "fr", "ellipsis"),
    # too little to be a request
    ("Hello.", "en", "too_short"),
    ("Thank.", "en", "too_short"),
    ("", "en", "empty"),
    ("   ", "en", "empty"),
    ("?", "en", "too_short"),
    # the unit is still to come
    ("Set a timer for 5.", "en", "trailing_number"),
    ("Wake me up at 7:30.", "en", "trailing_number"),
    # no rule for the language
    ("สวัสดีครับ.", "th", "unsupported_language"),
    ("Hello there.", "xx", "unsupported_language"),
    ("Hello there.", None, "unsupported_language"),
])
def test_a_part_of_a_request_is_not_complete(text: str, lang: str, reason: str) -> None:
    assert is_complete(text, lang) == Verdict(False, reason)


def test_what_the_rule_cannot_know() -> None:
    """The first half of a longer request that is a request itself reads as complete: the rule only narrows."""
    assert is_complete("Turn on the lights.", "en").complete  # "... in the kitchen" is still to come
    assert is_complete("What time does the library open?", "en").complete  # "... on Saturday?"


def test_punctuation_can_be_made_optional_but_a_trailing_mark_still_says_no() -> None:
    assert is_complete("what time is it", "en", require_terminal=False).complete
    assert not is_complete("what time is", "en", require_terminal=False).complete
    assert is_complete("turn on the lights,", "en", require_terminal=False) == Verdict(False, "trailing_mark")


def test_min_words_and_chars() -> None:
    assert not is_complete("Stop now.", "en", min_words=3).complete
    assert is_complete("Stop now.", "en", min_words=2).complete
    assert not is_complete("好吗？", "zh").complete  # fewer than 4 characters
    assert is_complete("现在几点了？", "zh").complete


def test_confidence_gate() -> None:
    kw = dict(text="Turn on the fan.", lang="en")
    assert is_complete(**kw, confidence=1.0).complete                                  # no minimum: ignored
    assert is_complete(**kw, confidence=0.6).complete
    assert is_complete(**kw, confidence=0.9, min_confidence=0.75).complete
    assert is_complete(**kw, confidence=0.6, min_confidence=0.75) == Verdict(False, "low_confidence")
    assert is_complete(**kw, min_confidence=0.75) == Verdict(False, "low_confidence")  # none reported fails a minimum


def test_an_intent_probe_can_only_say_no() -> None:
    assert is_complete("What time is it?", "en", intent_matched=None).complete
    assert is_complete("What time is it?", "en", intent_matched=True).complete
    assert is_complete("What time is it?", "en", intent_matched=False) == Verdict(False, "no_intent")
    # a yes from the probe does not rescue a part of a request
    assert not is_complete("What is the weather in", "en", intent_matched=True).complete


def test_language_tags() -> None:
    assert [language_of(x) for x in ("fr-CA", "fr_FR", "FR", " de ", None, "")] == ["fr", "fr", "fr", "de", "", ""]
    assert supported("fr-CA") and supported("ja-JP") and not supported("th-TH") and not supported(None)


def test_every_ui_language_but_thai_has_a_rule() -> None:
    ui = "az id ca cs da de et en es fr gl it nl pl pt sl sv vi tr ru uk he ar fa th zh ja ko".split()
    assert len(ui) == 28
    assert sorted(set(ui) - set(STOPWORDS)) == ["th"]
    assert all(STOPWORDS[lang] for lang in STOPWORDS)


def test_the_policy_is_off_by_default_and_reads_the_environment() -> None:
    assert not ReleasePolicy.from_config({}, env={}).enabled
    assert ReleasePolicy.from_config({}, env={"HIVEMIND_AUDIO_RELEASE_ON_COMPLETE": "1"}).enabled
    assert ReleasePolicy.from_config({"release_on_complete": True}, env={}).enabled
    assert not ReleasePolicy.from_config({"release_on_complete": "off"}, env={}).enabled
    p = ReleasePolicy.from_config({"release_on_complete": True, "release_langs": "en, fr-CA", "release_min_words": 3,
                                   "release_require_punctuation": False, "release_min_confidence": "0.8"}, env={})
    assert (p.langs, p.min_words, p.require_terminal, p.min_confidence) == (frozenset({"en", "fr"}), 3, False, 0.8)
    assert ReleasePolicy.from_config({"release_on_complete": True},
                                     env={"HIVEMIND_AUDIO_RELEASE_LANGS": "de,es"}).langs == frozenset({"de", "es"})
    # no list: the languages it was measured on; "*": every language with a rule
    assert ReleasePolicy.from_config({"release_on_complete": True}, env={}).langs == MEASURED_LANGS
    assert ReleasePolicy.from_config({"release_on_complete": True, "release_langs": ["*"]}, env={}).langs == frozenset()


def test_the_policy_says_nothing_when_it_has_nothing_to_say() -> None:
    off = ReleasePolicy()
    assert off.check([("What time is it?", 1.0)], "en") is None
    on = ReleasePolicy(enabled=True, langs=frozenset({"en"}))
    assert ReleasePolicy(enabled=True).check([("今天天气怎么样？", 1.0)], "zh") is None   # not measured: no flag by default
    assert ReleasePolicy(enabled=True, langs=frozenset()).check([("今天天气怎么样？", 1.0)], "zh") is True
    assert on.check([("What time is it?", 1.0)], "en-US") is True
    assert on.check([("What is the weather in", 1.0)], "en") is False
    assert on.check([("Quelle heure est-il ?", 1.0)], "fr") is None   # a language that is not released
    assert on.check([], "en") is None and on.check([("", 1.0)], "en") is None
    assert on.check(iter([("What time is it?", 1.0)]), "en") is True
    assert ReleasePolicy(enabled=True, min_confidence=0.8).check([("What time is it?", 0.5)], "en") is False


class SayingSTT:
    """An STT that says what it was told to."""

    def __init__(self, text: str, confidence: float = 1.0) -> None:
        self.answer = [(text, confidence)] if text else []

    def transcribe(self, audio, lang=None):
        return self.answer


class Host:
    """What an ``ASRHandler`` asks of its protocol, with a config block."""

    def __init__(self, stt, config=None) -> None:
        self.plugins = type("P", (), {"stt": stt})()
        self.config = config if config is not None else {}
        self.hm_protocol = None
        self.metadata_transformers = type("M", (), {"transform": staticmethod(lambda ctx: ctx)})()

    def accepts_audio_format(self, sample_rate, sample_width, client) -> bool:
        return (sample_rate, sample_width) == (16000, 2)

    def transform_audio(self, audio):
        return audio, {}

    def transform_utterances(self, utterances, lang):
        return utterances, {}


def answer(text: str, config=None, lang: str = "en-US", confidence: float = 1.0):
    handler = ASRHandler(Host(SayingSTT(text, confidence), config))
    client = make_client()
    handler.handle_transcribe_request(PCM, 16000, 2, lang, client)
    handler.worker.join()
    reply, = bus_replies(client, "recognizer_loop:transcribe.response")
    assert all(m.msg_type == HiveMessageType.BUS for m in client.sent)
    return handler, reply.data


def test_the_answer_has_no_flag_unless_it_is_switched_on() -> None:
    _, data = answer("What time is it?")
    assert "complete" not in data and data["transcriptions"] == [("What time is it?", 1.0)]
    _, data = answer("What time is it?", {"release_on_complete": False})
    assert "complete" not in data


def test_the_answer_carries_the_flag_when_switched_on() -> None:
    cfg = {"release_on_complete": True}
    handler, data = answer("What time is it?", cfg)
    assert data["complete"] is True and data["lang"] == "en-US"
    _, data = answer("What is the weather in", cfg)
    assert data["complete"] is False and data["transcriptions"] == [("What is the weather in", 1.0)]
    assert handler.release_counts == {True: 1}


def test_an_empty_or_failed_transcription_carries_no_flag() -> None:
    _, data = answer("", {"release_on_complete": True})
    assert data["transcriptions"] == [] and "complete" not in data


def test_the_flag_follows_the_language_list_and_the_confidence() -> None:
    cfg = {"release_on_complete": True, "release_langs": ["fr"], "release_min_confidence": 0.75}  # a list given
    _, data = answer("What time is it?", cfg)
    assert "complete" not in data                               # English is not released
    _, data = answer("Quelle heure est-il ?", cfg, lang="fr-FR", confidence=0.4)
    assert data["complete"] is False                            # the STT is not sure the sentence ended
    _, data = answer("Quelle heure est-il ?", cfg, lang="fr-FR", confidence=0.95)
    assert data["complete"] is True


def test_a_malformed_release_setting_is_ignored_while_the_feature_is_off_and_refused_when_it_is_on() -> None:
    bad = {"release_min_words": "many", "release_min_confidence": "high", "release_langs": 7}
    assert ReleasePolicy.from_config(bad, env={}) == ReleasePolicy(enabled=False)
    assert ReleasePolicy.from_config({**bad, "release_on_complete": False}, env={}).enabled is False
    with pytest.raises(ValueError):
        ReleasePolicy.from_config({"release_on_complete": True, "release_min_words": "many"}, env={})
    with pytest.raises(ValueError):
        ReleasePolicy.from_config({"release_on_complete": True, "release_min_confidence": "high"}, env={})


def test_the_stt_answers_normally_when_a_release_setting_is_malformed_and_the_feature_is_off() -> None:
    _, data = answer("What time is it?", {"release_min_words": "many"})
    assert "error" not in data and "complete" not in data and data["transcriptions"] == [("What time is it?", 1.0)]


def test_the_environment_does_not_leak_into_a_test(monkeypatch) -> None:
    import os
    assert "HIVEMIND_AUDIO_RELEASE_ON_COMPLETE" not in os.environ and "HIVEMIND_AUDIO_RELEASE_LANGS" not in os.environ
