"""E2E tests for ``early_skill``: a read-only answer starts when the words exist and is held for the question.

Topology: one master running the real ``AudioBinaryProtocol`` with ``early_skill`` on, one satellite that does what
a Thalovant Mini does (uploads audio for its words, then asks for them with ``recognizer_loop:utterance``). A
small stand-in for ovos-core sits on the master's agent bus: it answers ``intent.service.intent.get`` and runs a
"skill" for ``recognizer_loop:utterance``, counting every run, so each test can say how many times a handler ran
and what the satellite was sent.

All sentences are made up; the people in them are not real.
"""
import threading
import time
from typing import Dict, List, Optional

import pytest
from hivemind_bus_client.message import HiveMessage, HiveMessageType
from hivemind_bus_client.serialization import HiveMindBinaryPayloadType
from hivescope.scenarios import single_satellite
from ovos_bus_client.message import Message
from ovos_plugin_manager.templates.tts import TTS

import hivemind_audio_binary_protocol.protocol as protocol_module
from hivemind_audio_binary_protocol import early as early_module
from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol, PluginOptions

from .conftest import _AUDIO_TYPES, StubSTT, StubVAD, StubWakeWord, make_pcm_bytes, make_wav_bytes

TIME_INTENT = {"intent_name": "thalovant-skill-date-time.thalovant:time.current.intent",
               "skill_id": "thalovant-skill-date-time.thalovant"}
TIMER_INTENT = {"intent_name": "thalovant-skill-timer.thalovant:timer.set.intent",
                "skill_id": "thalovant-skill-timer.thalovant"}
ALLOW = ["thalovant-skill-date-time.thalovant:*", "thalovant-skill-weather.thalovant"]
PLACE = {"city": {"name": "Saint-Zoé"}, "timezone": {"code": "America/Toronto"}}


class ScriptedSTT(StubSTT):
    """Hears whatever ``text`` says."""

    def __init__(self) -> None:
        super().__init__()
        self.text = "what time is it"

    def transcribe(self, audio, lang=None):
        super().transcribe(audio, lang)
        return [(self.text, 0.99)]


class CountingTTS(TTS):
    """A TTS that counts the sentences it was asked for."""

    def __init__(self) -> None:
        super().__init__(config={"enable_cache": False})
        self.sentences: List[str] = []
        self.asked = threading.Event()

    @property
    def plugin_id(self) -> str:
        return "counting-tts"

    def get_tts(self, sentence, wav_file, lang=None, voice=None):
        self.sentences.append(sentence)
        self.asked.set()
        with open(wav_file, "wb") as f:
            f.write(make_wav_bytes(8))
        return wav_file, None


class FakeCore:
    """What ovos-core does on the agent bus, for the two messages early_skill uses.

    ``intents`` maps a word to the intent it matches; ``runs`` records every ``recognizer_loop:utterance`` a
    "skill" ran for, with the request id it carried; ``side_effects`` records the runs of a timer.
    """

    def __init__(self, bus) -> None:
        self.bus = bus
        self.intents: Dict[str, Optional[dict]] = {"time": TIME_INTENT, "timer": TIMER_INTENT}
        self.probes: List[str] = []
        self.runs: List[tuple] = []
        self.side_effects: List[str] = []
        self.probe_gate = threading.Event()
        self.probe_gate.set()
        self.sentences = 1
        bus.on("intent.service.intent.get", self.on_probe)
        bus.on("recognizer_loop:utterance", self.on_utterance)

    def match(self, text: str) -> Optional[dict]:
        for word in ("timer", "time"):
            if word in text:
                return self.intents[word]
        return None

    def on_probe(self, message: Message) -> None:
        self.probes.append(message.data["utterance"])
        assert self.probe_gate.wait(5), "test never opened the probe gate"
        self.bus.emit(message.reply("intent.service.intent.reply",
                                    {"intent": self.match(message.data["utterance"]),
                                     "utterance": message.data["utterance"]}))

    def on_utterance(self, message: Message) -> None:
        text = message.data["utterances"][0]
        self.runs.append((text, message.context.get("request_id")))
        intent = self.match(text)
        if intent is TIMER_INTENT:
            self.side_effects.append(text)
        for n in range(self.sentences):
            self.bus.emit(message.reply("speak", {"utterance": f"Il est midi, Zoé Bérubé. {n}", "lang": "fr-CA"}))
        self.bus.emit(message.reply("ovos.utterance.handled", {}))


class Rig:
    """The topology, the stand-in core, and what the satellite received."""

    def __init__(self, builder, master, satellite, protocol, stt, tts, core) -> None:
        self.builder, self.master, self.satellite = builder, master, satellite
        self.protocol, self.stt, self.tts, self.core = protocol, stt, tts, core
        self.received: List[Message] = []
        self.lock = threading.Lock()
        for kind in ("speak", "ovos.utterance.handled", "hive.policy.denied", "recognizer_loop:transcribe.response"):
            satellite.internal_bus.on(kind, self._note)
        self.counter = 0

    def _note(self, message: Message) -> None:
        with self.lock:
            self.received.append(message)

    def of_type(self, msg_type: str) -> List[Message]:
        with self.lock:
            return [m for m in self.received if m.msg_type == msg_type]

    def wait_for(self, msg_type: str, count: int = 1, timeout: float = 3.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if len(self.of_type(msg_type)) >= count:
                return True
            time.sleep(0.01)
        return False

    def words(self, text: str) -> None:
        """The satellite uploads a question and gets its words back."""
        self.stt.text = text
        before = len(self.of_type("recognizer_loop:transcribe.response"))
        self.satellite.send(HiveMessage(
            HiveMessageType.BINARY, payload=make_pcm_bytes(2000),
            bin_type=HiveMindBinaryPayloadType.STT_AUDIO_TRANSCRIBE,
            metadata={"sample_rate": 16000, "sample_width": 2, "lang": "en-us"}))
        assert self.wait_for("recognizer_loop:transcribe.response", before + 1), "no words came back"

    def ask(self, text: str, place: Optional[dict] = None, lang: str = "en-US") -> str:
        """The satellite asks, as a Mini does; returns the request id it used."""
        self.counter += 1
        request_id = f"ask-{self.counter}"
        context = {"request_id": request_id, "thalovant_request_id": request_id,
                   "session": {"session_id": "mini-session", "lang": lang, "request_id": request_id},
                   "stt_lang": lang, "location": place if place is not None else PLACE,
                   "system_unit": "metric"}
        self.satellite.send(Message("recognizer_loop:utterance", {"utterances": [text], "lang": lang}, context))
        return request_id

    def first_turn(self) -> None:
        """A turn with no early run: the satellite's context is learnt from the question it asks."""
        self.words("what is the date")
        rid = self.ask("what is the date")
        assert self.wait_for("ovos.utterance.handled", 1)
        self.received.clear()
        self.core.runs.clear()


@pytest.fixture
def rig(monkeypatch):
    """A rig with early_skill on, the date-time intent allowed, and a first turn done."""
    yield from _make_rig(monkeypatch, {"early_skill": True, "early_skill_allow": ALLOW})


def _make_rig(monkeypatch, extra: dict, warm: bool = True):
    stub_ww = StubWakeWord()
    monkeypatch.setattr(protocol_module.OVOSWakeWordFactory, "create_hotword",
                        staticmethod(lambda *a, **k: stub_ww))
    builder = single_satellite(allowed_types=_AUDIO_TYPES)
    master = builder.get_master("M0")
    stt, tts = ScriptedSTT(), CountingTTS()
    core = FakeCore(master.agent_protocol.bus)
    config = {"hotwords": {"dummy": {"module": "stub"}}, "tts_prefetch": True}
    config.update(extra)
    protocol = AudioBinaryProtocol(agent_protocol=master.agent_protocol,
                                   plugins=PluginOptions(wakeword="dummy", tts=tts, stt=stt, vad=StubVAD()),
                                   config=config)
    protocol.hm_protocol = master.hm_protocol
    master.hm_protocol.binary_data_protocol = protocol
    AudioBinaryProtocol.listeners = {}
    builder.start_all()
    satellite = builder.get_satellite("S0")
    r = Rig(builder, master, satellite, protocol, stt, tts, core)
    try:
        if warm:
            r.first_turn()
        yield r
    finally:
        protocol.stop_early()
        builder.stop_all()
        AudioBinaryProtocol.listeners = {}


class TestEarlyRun:

    def test_reply_is_held_until_the_question_then_sent_under_its_ids(self, rig):
        """The skill ran at the words; the satellite hears nothing until it asks, then gets the reply as its own."""
        rig.words("what time is it")
        assert _eventually(lambda: len(rig.core.runs) == 1), "the answer did not start when the words came"
        assert rig.core.runs[0][1].startswith("early-")
        time.sleep(0.3)
        assert rig.of_type("speak") == [], "a held reply reached the satellite before it asked"
        assert rig.of_type("ovos.utterance.handled") == []

        asked = rig.ask("what time is it")
        assert rig.wait_for("ovos.utterance.handled")
        speaks = rig.of_type("speak")
        assert len(speaks) == 1
        assert speaks[0].context["request_id"] == asked
        assert speaks[0].context["thalovant_request_id"] == asked
        assert speaks[0].context["session"]["request_id"] == asked
        assert rig.of_type("ovos.utterance.handled")[0].context["request_id"] == asked
        assert len(rig.core.runs) == 1, "the question ran the skill a second time"
        assert rig.protocol._early.stats["adopted"] == 1

    def test_several_sentences_are_sent_in_order(self, rig):
        rig.core.sentences = 3
        rig.words("what time is it")
        assert _eventually(lambda: len(rig.core.runs) == 1)
        time.sleep(0.2)
        rig.ask("what time is it")
        assert rig.wait_for("ovos.utterance.handled")
        assert [m.data["utterance"][-1] for m in rig.of_type("speak")] == ["0", "1", "2"]

    def test_messages_after_adoption_are_renamed_too(self, rig):
        """A skill still speaking when the question arrives has its later sentences sent under the question's ids."""
        rig.words("what time is it")
        assert _eventually(lambda: len(rig.core.runs) == 1)
        asked = rig.ask("what time is it")
        assert rig.wait_for("ovos.utterance.handled")
        peer = next(iter(rig.master.hm_protocol.clients))
        rig.master.agent_protocol.bus.emit(Message(
            "speak", {"utterance": "Une dernière chose."},
            {"request_id": rig.core.runs[0][1], "destination": [peer], "source": "skills"}))
        assert _eventually(lambda: any(m.data["utterance"] == "Une dernière chose."
                                       for m in rig.of_type("speak")))
        late = [m for m in rig.of_type("speak") if m.data["utterance"] == "Une dernière chose."][0]
        assert late.context["request_id"] == asked


class TestRaceAndMismatch:

    def test_words_changed_after_the_early_start_drop_the_early_reply(self, rig):
        """The Mini discarded the words and asked again with more: the early reply never reaches it."""
        rig.words("what time is it")
        assert _eventually(lambda: len(rig.core.runs) == 1)
        asked = rig.ask("what time is it in Montréal tomorrow")
        assert rig.wait_for("ovos.utterance.handled")
        speaks = rig.of_type("speak")
        assert len(speaks) == 1 and speaks[0].context["request_id"] == asked
        assert [r[0] for r in rig.core.runs] == ["what time is it", "what time is it in Montréal tomorrow"]
        assert not any(m.context.get("request_id", "").startswith("early-") for m in rig.received)
        assert rig.protocol._early.stats["mismatch"] == 1
        assert rig.protocol._early.stats["adopted"] == 0

    def test_a_late_message_of_a_dropped_run_is_swallowed(self, rig):
        """The early skill answers after its words were dropped: that sentence is not sent."""
        rig.core.sentences = 0
        rig.words("what time is it")
        assert _eventually(lambda: len(rig.core.runs) == 1)
        rig.ask("what time is it tomorrow")
        assert rig.wait_for("ovos.utterance.handled")
        before = len(rig.received)
        run_id = rig.core.runs[0][1]
        peer = next(iter(rig.master.hm_protocol.clients))
        rig.master.agent_protocol.bus.emit(Message(
            "speak", {"utterance": "Trop tard."},
            {"request_id": run_id, "destination": [peer], "source": "skills"}))
        time.sleep(0.2)
        assert len(rig.received) == before

    def test_a_different_place_is_a_different_question(self, rig):
        """Same words, but the Mini now reports another place: the early answer was for the old one."""
        rig.words("what time is it")
        assert _eventually(lambda: len(rig.core.runs) == 1)
        other = {"city": {"name": "Rivière-Zoé"}, "timezone": {"code": "America/Vancouver"}}
        rig.ask("what time is it", place=other)
        assert rig.wait_for("ovos.utterance.handled")
        assert len(rig.core.runs) == 2
        assert rig.protocol._early.stats["mismatch"] == 1

    def test_same_words_in_other_case_and_punctuation_still_match(self, rig):
        rig.words("What time is it?")
        assert _eventually(lambda: len(rig.core.runs) == 1)
        rig.ask("what time is it")
        assert rig.wait_for("ovos.utterance.handled")
        assert len(rig.core.runs) == 1
        assert rig.protocol._early.stats["adopted"] == 1

    def test_the_question_before_the_intent_is_known_runs_normally(self, rig):
        """A question that outruns the probe is asked as usual; the probe's late answer starts nothing."""
        rig.core.probe_gate.clear()
        rig.words("what time is it")
        assert _eventually(lambda: len(rig.core.probes) == 1)
        asked = rig.ask("what time is it")
        assert rig.wait_for("ovos.utterance.handled")
        rig.core.probe_gate.set()
        time.sleep(0.3)
        assert [r[1] for r in rig.core.runs] == [asked]
        assert len(rig.of_type("speak")) == 1


class TestSideEffects:

    def test_a_side_effect_intent_never_starts_early(self, rig):
        """A timer is not on the allow list: nothing runs until the Mini asks, and then it runs once."""
        rig.words("set a timer for five minutes")
        assert _eventually(lambda: len(rig.core.probes) == 1)
        time.sleep(0.4)
        assert rig.core.runs == [] and rig.core.side_effects == [], "a side-effect intent started on the words"
        assert rig.of_type("speak") == []
        rig.ask("set a timer for five minutes")
        assert rig.wait_for("ovos.utterance.handled")
        assert len(rig.core.side_effects) == 1
        assert rig.protocol._early.stats["not_allowed"] == 1

    def test_no_match_starts_nothing(self, rig):
        rig.words("tell me about the weather in Saint-Zoé")
        assert _eventually(lambda: len(rig.core.probes) == 1)
        time.sleep(0.3)
        assert rig.core.runs == []
        assert rig.protocol._early.stats["no_match"] == 1

    def test_an_empty_allow_list_starts_nothing(self, monkeypatch):
        for r in _make_rig(monkeypatch, {"early_skill": True, "early_skill_allow": []}):
            r.words("what time is it")
            time.sleep(0.4)
            assert r.core.runs == [] and r.core.probes == []

    def test_the_first_question_of_a_connection_is_never_early(self, monkeypatch):
        """There is no context to copy yet: it would be a guess at the place and region."""
        for r in _make_rig(monkeypatch, {"early_skill": True, "early_skill_allow": ALLOW}, warm=False):
            r.words("what time is it")
            time.sleep(0.4)
            assert r.core.runs == [] and r.core.probes == []
            assert r.protocol._early.stats["no_context"] == 1

    def test_off_by_default(self, monkeypatch):
        for r in _make_rig(monkeypatch, {}):
            r.words("what time is it")
            time.sleep(0.4)
            assert r.protocol._early is None
            assert r.core.runs == [] and r.core.probes == []


class TestExpiry:

    def test_an_answer_nobody_asked_for_is_dropped(self, monkeypatch):
        for r in _make_rig(monkeypatch, {"early_skill": True, "early_skill_allow": ALLOW,
                                         "early_skill_ttl_ms": 300}):
            r.words("what time is it")
            assert _eventually(lambda: len(r.core.runs) == 1)
            assert _eventually(lambda: r.protocol._early.stats["expired"] == 1, 2)
            assert r.of_type("speak") == []
            asked = r.ask("what time is it")
            assert r.wait_for("ovos.utterance.handled")
            assert [x[1] for x in r.core.runs][-1] == asked, "an expired answer was used for a later question"
            assert len(r.core.runs) == 2
            assert all(m.context["request_id"] == asked for m in r.of_type("speak"))

    def test_a_disconnect_drops_the_run(self, rig):
        rig.words("what time is it")
        assert _eventually(lambda: len(rig.core.runs) == 1)
        peer = next(iter(rig.master.hm_protocol.clients))
        rig.protocol._early.drop(peer)
        assert rig.protocol._early._by_peer == {}
        time.sleep(0.2)
        assert rig.of_type("speak") == []


def _eventually(check, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False
