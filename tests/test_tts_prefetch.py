"""TTS prefetch and shared synthesis.

A client that may ask for ``speak:synth`` (a thin satellite such as a
Thalovant Mini) receives each reply sentence as ``speak``, then asks the hub
for its audio. Without prefetch the synthesis starts only when that request
has made the round trip back; with prefetch it starts when the hub forwards
the ``speak``, and the request takes the finished file or joins the running
synthesis. Either way the sentence is synthesised once.

The TTS here is a real ``ovos_plugin_manager`` TTS template (its cache, its
context, its ``synth``) whose ``get_tts`` counts calls and can be held open,
so every test asserts how many times the engine actually ran.
"""
import os
import threading
import time
from unittest.mock import MagicMock

import pytest
from hivemind_bus_client.message import HiveMessageType, HiveMindBinaryPayloadType
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session
from ovos_plugin_manager.templates.tts import TTS, TTSContext
from ovos_utils.fakebus import FakeBus

from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol, PluginOptions

PEER = "Thalovant Mini 7E8D::mini-session"
SENTENCE = "Il est trois heures dix, Zoé Bérubé."


class CountingTTS(TTS):
    """Writes a distinct WAV per call; ``gate`` holds a call open until set."""

    made: list = []

    def __init__(self, cache_dir: str, enable_cache: bool = True, fail_first: bool = False):
        super().__init__(config={"preloaded_cache": cache_dir, "enable_cache": enable_cache})
        CountingTTS.made.append(self)
        self.calls: list = []
        self.files: list = []
        self.started = threading.Event()
        self.gate = threading.Event()
        self.gate.set()
        self.holds: dict = {}  # sentence -> Event, holds only that sentence
        self.fail_first = fail_first
        self.fail_calls: set = set()  # call numbers (1-based) that raise
        self._lock = threading.Lock()

    @property
    def plugin_id(self) -> str:
        return "counting-tts"

    def get_tts(self, sentence, wav_file, lang=None, voice=None):
        with self._lock:
            self.calls.append((sentence, lang))
            self.files.append(wav_file)
            n = len(self.calls)
        self.started.set()
        assert self.gate.wait(10), "test gate never opened"
        hold = self.holds.get(sentence)
        if hold is not None:
            assert hold.wait(10), "test hold never released"
        if (self.fail_first and n == 1) or n in self.fail_calls:
            raise RuntimeError("phoonnx answered 500")
        with open(wav_file, "wb") as f:
            f.write(b"RIFF" + str(n).encode() + sentence.encode("utf-8"))
        return wav_file, None


class Client:
    """The parts of a HiveMindClientConnection the protocol reads."""

    def __init__(self, peer: str = PEER, allowed=("recognizer_loop:utterance", "speak:synth"),
                 lang: str = "en-US", session_id: str = "mini-session"):
        self.peer = peer
        self.allowed_types = list(allowed)
        self.is_admin = False
        self.sess = Session(session_id=session_id, lang=lang)
        self.sent: list = []

    def send(self, message) -> None:
        self.sent.append(message)


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # the plugin template keeps its caches per voice on the class
    monkeypatch.setattr(TTSContext, "_caches", {})
    yield str(tmp_path / "tts-cache")
    # a failed test must not leave a synthesis thread held open
    for tts in CountingTTS.made:
        tts.gate.set()
        for hold in tts.holds.values():
            hold.set()
    CountingTTS.made.clear()


def make_protocol(tts: TTS, clients: list, config: dict = None) -> AudioBinaryProtocol:
    """A protocol built the way hivemind-core builds it, on a fake agent bus."""
    agent = MagicMock()
    agent.bus = FakeBus()
    proto = AudioBinaryProtocol(
        agent_protocol=agent,
        plugins=PluginOptions(wakeword="dummy", tts=tts, stt=MagicMock(), vad=MagicMock()),
        config={"hotwords": {"dummy": {"module": "stub"}}, **(config or {})},
    )
    proto.hm_protocol = MagicMock()
    proto.hm_protocol.clients = {c.peer: c for c in clients}
    return proto


def reply_speak(utterance: str = SENTENCE, peer: str = PEER, lang: str = "fr-FR",
                msg_type: str = "speak") -> Message:
    """A skill's reply as ovos-core emits it: addressed back to the asking peer,
    carrying the session of the question (here a French question)."""
    return Message(msg_type, {"utterance": utterance, "lang": lang},
                   {"destination": [peer], "source": "skills",
                    "session": {"session_id": f"ns:{peer}", "lang": lang}})


def board_synth(client: Client, utterance: str = SENTENCE, lang: str = "fr-FR") -> Message:
    """The board's speak:synth after hivemind-core installed the session: the
    connection's HELLO session overlaid with the one field the board sends
    (session_id)."""
    session = client.sess.serialize()
    session["session_id"] = "ns:mini-session"
    return Message("speak:synth", {"utterance": utterance, "lang": lang},
                   {"source": client.peer, "destination": "audio", "session": session})


def wait_for(predicate, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def ask(proto: AudioBinaryProtocol, message: Message, timeout: float = 10.0) -> None:
    """Hand the protocol a client's speak:synth, as the agent bus does, and
    wait until it is answered (answers are sent from threads of their own)."""
    peer = message.context["source"]
    proto.handle_speak_synth(message)
    wait_for(lambda: peer not in proto._synth_turns, timeout)


def tts_audio(client: Client) -> list:
    return [m for m in client.sent
            if m.msg_type == HiveMessageType.BINARY
            and m.bin_type == HiveMindBinaryPayloadType.TTS_AUDIO]


def test_speak_is_synthesised_ahead_and_the_request_takes_it(cache_dir):
    tts = CountingTTS(cache_dir)
    board = Client()
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak())
    wait_for(lambda: len(tts.calls) == 1)
    wait_for(lambda: proto._prefetch_pending == 0)

    ask(proto, board_synth(board))

    assert len(tts.calls) == 1, "the request synthesised the sentence a second time"
    (audio,) = tts_audio(board)
    assert audio.payload.startswith(b"RIFF1"), "the request did not get the prefetched file"
    assert audio.metadata["utterance"] == SENTENCE


def test_the_current_spelling_is_synthesised_ahead_too(cache_dir):
    """ovos-core with its legacy bus names off emits only ovos.utterance.speak."""
    tts = CountingTTS(cache_dir)
    board = Client()
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak(msg_type="ovos.utterance.speak"))
    wait_for(lambda: len(tts.calls) == 1)
    wait_for(lambda: proto._prefetch_pending == 0)
    ask(proto, board_synth(board))

    assert len(tts.calls) == 1


def test_both_spellings_of_one_reply_are_synthesised_once(cache_dir):
    tts = CountingTTS(cache_dir)
    board = Client()
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak(msg_type="ovos.utterance.speak"))
    proto.agent_protocol.bus.emit(reply_speak(msg_type="speak"))
    wait_for(lambda: proto._prefetch_pending == 0)
    ask(proto, board_synth(board))

    assert len(tts.calls) == 1


def test_request_joins_a_synthesis_still_running(cache_dir):
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    board = Client()
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak())
    assert tts.started.wait(5)

    answered = threading.Thread(target=ask, args=(proto, board_synth(board),))
    answered.start()
    time.sleep(0.2)
    assert not tts_audio(board), "answered before the synthesis finished"
    assert len(tts.calls) == 1, "the request started its own synthesis instead of joining"

    tts.gate.set()
    answered.join(5)
    assert not answered.is_alive()
    assert len(tts.calls) == 1
    assert tts_audio(board)[0].payload.startswith(b"RIFF1")


def test_prefetch_uses_the_voice_and_language_of_the_later_request(cache_dir):
    """The question was French, the connection's session is English: the board's
    speak:synth carries only its session id, so the TTS language is the
    connection's. The prefetch must use the same, or it fills the wrong cache
    entry and the request synthesises again."""
    tts = CountingTTS(cache_dir)
    board = Client(lang="en-US")
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak(lang="fr-FR"))
    wait_for(lambda: proto._prefetch_pending == 0)
    ask(proto, board_synth(board, lang="fr-FR"))

    assert len(tts.calls) == 1
    assert tts.calls[0][1] == "en-US"


def test_a_client_whose_session_is_called_default_keeps_its_language(cache_dir):
    """hivemind-core namespaces a non-admin client's "default" session, so its
    speak:synth reads the client's language, not the hub's default session."""
    tts = CountingTTS(cache_dir)
    board = Client(lang="de-DE", session_id="default")
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak())
    wait_for(lambda: proto._prefetch_pending == 0)
    ask(proto, board_synth(board))

    assert [c[1] for c in tts.calls] == ["de-DE"]


def test_prefetch_learns_the_language_a_client_asks_in(cache_dir):
    tts = CountingTTS(cache_dir)
    board = Client(lang="en-US")
    proto = make_protocol(tts, [board])

    # this client sends its own session language with each request
    first = board_synth(board, utterance="Bonjour.")
    first.context["session"]["lang"] = "fr-FR"
    ask(proto, first)

    proto.agent_protocol.bus.emit(reply_speak())
    wait_for(lambda: proto._prefetch_pending == 0)
    second = board_synth(board)
    second.context["session"]["lang"] = "fr-FR"
    ask(proto, second)

    assert [c[1] for c in tts.calls] == ["fr-FR", "fr-FR"]
    assert len(tts.calls) == 2, "the second sentence was synthesised twice"


def test_no_prefetch_for_a_client_that_cannot_ask_for_audio(cache_dir):
    tts = CountingTTS(cache_dir)
    phone = Client(allowed=("recognizer_loop:utterance",))
    proto = make_protocol(tts, [phone])

    proto.agent_protocol.bus.emit(reply_speak())
    time.sleep(0.2)

    assert tts.calls == []


def test_no_prefetch_for_a_peer_that_is_not_connected_or_a_request(cache_dir):
    tts = CountingTTS(cache_dir)
    board = Client()
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak(peer="Gone::x"))
    request = reply_speak()
    request.context["source"] = PEER  # a peer's own message on its way in
    proto.agent_protocol.bus.emit(request)
    proto.agent_protocol.bus.emit(Message("speak", {"utterance": SENTENCE}, {}))
    time.sleep(0.2)

    assert tts.calls == []


def test_prefetch_can_be_switched_off(cache_dir):
    tts = CountingTTS(cache_dir)
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_prefetch": False})

    proto.agent_protocol.bus.emit(reply_speak())
    time.sleep(0.2)
    assert tts.calls == []

    ask(proto, board_synth(board))
    assert len(tts.calls) == 1
    assert len(tts_audio(board)) == 1


def test_two_requests_for_one_sentence_share_one_synthesis(cache_dir):
    """No prefetch involved: two clients ask for the same sentence at once."""
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    first, second = Client(peer="a::1"), Client(peer="b::1")
    proto = make_protocol(tts, [first, second], config={"tts_prefetch": False})

    threads = [threading.Thread(target=ask, args=(proto, board_synth(c),))
               for c in (first, second)]
    threads[0].start()
    assert tts.started.wait(5)
    threads[1].start()
    time.sleep(0.2)
    tts.gate.set()
    for t in threads:
        t.join(5)

    assert len(tts.calls) == 1
    assert len(tts_audio(first)) == 1 and len(tts_audio(second)) == 1


def test_a_failed_prefetch_does_not_fail_the_request(cache_dir):
    tts = CountingTTS(cache_dir, fail_first=True)
    board = Client()
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak())
    wait_for(lambda: proto._prefetch_pending == 0)
    ask(proto, board_synth(board))

    assert len(tts.calls) == 2, "the request should have synthesised after the failed prefetch"
    assert tts_audio(board)[0].payload.startswith(b"RIFF2")


def test_shared_result_serves_the_request_with_the_plugin_cache_off(cache_dir):
    tts = CountingTTS(cache_dir, enable_cache=False)
    board = Client()
    proto = make_protocol(tts, [board])

    proto.agent_protocol.bus.emit(reply_speak())
    wait_for(lambda: proto._prefetch_pending == 0)
    ask(proto, board_synth(board))

    assert len(tts.calls) == 1


def test_finished_results_expire(cache_dir):
    tts = CountingTTS(cache_dir, enable_cache=False)
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_result_ttl": 0})

    proto.agent_protocol.bus.emit(reply_speak())
    wait_for(lambda: proto._prefetch_pending == 0)
    time.sleep(0.01)
    ask(proto, board_synth(board))

    assert len(tts.calls) == 2
    assert len(proto._synths) == 1


def test_a_reply_is_synthesised_one_sentence_at_a_time_first_sentence_first(cache_dir):
    """phoonnx uses every core it has: a second synthesis at the same time
    only slows the first sentence, the one the listener waits for."""
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    board = Client()
    proto = make_protocol(tts, [board])

    for sentence in ("One.", "Two.", "Three."):
        proto.agent_protocol.bus.emit(reply_speak(utterance=sentence))
    wait_for(lambda: len(tts.calls) == 1)
    time.sleep(0.2)
    assert [c[0] for c in tts.calls] == ["One."], "a later sentence ran beside the first"
    tts.gate.set()
    wait_for(lambda: proto._prefetch_pending == 0)
    for sentence in ("One.", "Two.", "Three."):
        ask(proto, board_synth(board, utterance=sentence))

    assert [c[0] for c in tts.calls] == ["One.", "Two.", "Three."]
    assert [a.metadata["utterance"] for a in tts_audio(board)] == ["One.", "Two.", "Three."]


def test_a_reply_is_synthesised_in_parallel_when_allowed(cache_dir):
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_synth_concurrency": 2})

    for sentence in ("One.", "Two.", "Three."):
        proto.agent_protocol.bus.emit(reply_speak(utterance=sentence))
    wait_for(lambda: len(tts.calls) == 2)  # the default two prefetch threads
    tts.gate.set()
    wait_for(lambda: proto._prefetch_pending == 0)
    for sentence in ("One.", "Two.", "Three."):
        ask(proto, board_synth(board, utterance=sentence))

    assert sorted(c[0] for c in tts.calls) == ["One.", "Three.", "Two."]
    assert [a.metadata["utterance"] for a in tts_audio(board)] == ["One.", "Two.", "Three."]


def test_a_later_request_waits_behind_an_earlier_sentence(cache_dir):
    """Sentence 3's own request (its prefetch not started yet) does not jump
    ahead of sentence 2, which was seen first."""
    tts = CountingTTS(cache_dir)
    tts.holds["One."] = threading.Event()
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_prefetch_workers": 1})

    for sentence in ("One.", "Two.", "Three."):
        proto.agent_protocol.bus.emit(reply_speak(utterance=sentence))
    wait_for(lambda: len(tts.calls) == 1)
    proto.handle_speak_synth(board_synth(board, utterance="Three."))
    time.sleep(0.2)
    tts.holds["One."].set()
    wait_for(lambda: proto._prefetch_pending == 0 and board.peer not in proto._synth_turns)

    assert [c[0] for c in tts.calls] == ["One.", "Two.", "Three."]


def test_the_synth_gate_lets_the_earliest_waiter_go_first():
    from hivemind_audio_binary_protocol.protocol import SynthGate
    gate, ran = SynthGate(1), []
    holder = threading.Event()

    def first():
        with gate.turn(0):
            holder.wait(5)
            ran.append(0)

    def later(order):
        with gate.turn(order):
            ran.append(order)

    threads = [threading.Thread(target=first)]
    threads[0].start()
    time.sleep(0.05)
    for order in (5, 3, 4):
        threads.append(threading.Thread(target=later, args=(order,)))
        threads[-1].start()
        time.sleep(0.05)
    holder.set()
    for t in threads:
        t.join(5)
    assert ran == [0, 3, 4, 5]


def _enter_in_turn(gate, order, ran, delay=0.0):
    """A thread that reaches ``gate.turn(order)`` after ``delay`` seconds."""
    def run():
        time.sleep(delay)
        with gate.turn(order):
            ran.append(order)
    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_the_synth_gate_waits_for_an_earlier_place_still_on_its_way():
    """Two prefetch threads start together; the second sentence's thread
    can reach the gate first. The first sentence still goes first."""
    from hivemind_audio_binary_protocol.protocol import SynthGate
    gate, ran = SynthGate(1), []
    first, second = gate.reserve(), gate.reserve()

    threads = [_enter_in_turn(gate, second, ran), _enter_in_turn(gate, first, ran, delay=0.05)]
    for t in threads:
        t.join(5)
    assert ran == [first, second]


def test_the_synth_gate_waits_for_a_missing_place_only_briefly():
    from hivemind_audio_binary_protocol.protocol import SynthGate
    gate, ran = SynthGate(1, grace=0.2), []
    gate.reserve()  # never comes
    late = gate.reserve()

    started = time.monotonic()
    _enter_in_turn(gate, late, ran).join(5)
    waited = time.monotonic() - started
    assert ran == [late] and 0.15 <= waited < 1.0, waited

    started = time.monotonic()
    _enter_in_turn(gate, gate.reserve(), ran).join(5)
    assert time.monotonic() - started < 0.1, "a place that missed its turn was waited for twice"


def test_a_released_place_is_not_waited_for():
    from hivemind_audio_binary_protocol.protocol import SynthGate
    gate, ran = SynthGate(1, grace=5.0), []
    skipped, late = gate.reserve(), gate.reserve()

    thread = _enter_in_turn(gate, late, ran)
    time.sleep(0.05)
    started = time.monotonic()
    gate.release(skipped)
    thread.join(5)
    assert ran == [late] and time.monotonic() - started < 0.5


def test_a_reply_starts_with_its_first_sentence_whichever_thread_comes_first(cache_dir):
    """The first sentence's prefetch thread is slower to reach the TTS (its
    dialog transformers take longer); the second sentence must not take the
    engine first."""
    tts = CountingTTS(cache_dir)
    board = Client()
    proto = make_protocol(tts, [board])
    transform = proto.transform_dialogs

    def slow_first(utterance, lang):
        if utterance == "One.":
            time.sleep(0.05)
        return transform(utterance, lang)

    proto.transform_dialogs = slow_first
    for sentence in ("One.", "Two.", "Three."):
        proto.agent_protocol.bus.emit(reply_speak(utterance=sentence))
    wait_for(lambda: proto._prefetch_pending == 0)

    assert [c[0] for c in tts.calls] == ["One.", "Two.", "Three."]


def test_a_sentence_under_both_spellings_does_not_hold_a_prefetch_thread(cache_dir):
    """Each sentence of a reply arrives under both bus names. The duplicate of
    sentence A must not sit on the second prefetch thread waiting for A while
    sentence B is queued: B starts while A is still being synthesised."""
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_synth_concurrency": 2})

    for sentence in ("One.", "Two."):
        proto.agent_protocol.bus.emit(reply_speak(utterance=sentence, msg_type="speak"))
        proto.agent_protocol.bus.emit(reply_speak(utterance=sentence, msg_type="ovos.utterance.speak"))
    wait_for(lambda: len(tts.calls) == 2, timeout=2)
    tts.gate.set()
    wait_for(lambda: proto._prefetch_pending == 0)

    assert sorted(c[0] for c in tts.calls) == ["One.", "Two."]


def test_a_request_that_stops_waiting_does_not_write_the_running_synthesis_file(cache_dir):
    """A request that gives up on a synthesis still running must not
    synthesise into the same TTS cache file: that would truncate the file
    the running synthesis writes, and later readers would get a broken WAV."""
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_join_timeout": 0.2, "tts_synth_concurrency": 2})

    proto.agent_protocol.bus.emit(reply_speak())
    assert tts.started.wait(5)
    answered = threading.Thread(target=ask, args=(proto, board_synth(board),))
    answered.start()
    wait_for(lambda: len(tts.calls) == 2)
    tts.gate.set()
    answered.join(5)
    wait_for(lambda: proto._prefetch_pending == 0)

    assert tts.files[0] != tts.files[1], "the request wrote the running synthesis's cache file"
    with open(tts.files[0], "rb") as f:
        assert f.read().startswith(b"RIFF1"), "the shared synthesis's file was overwritten"
    (audio,) = tts_audio(board)
    assert audio.payload.startswith(b"RIFF2")
    assert not os.path.exists(tts.files[1]), "the request's own file was left behind"
    assert os.path.exists(tts.files[0]), "the shared cache file was deleted"


def test_a_failed_private_synthesis_leaves_no_file(cache_dir):
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    tts.fail_calls = {2}
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_join_timeout": 0.2, "tts_synth_concurrency": 2})

    proto.agent_protocol.bus.emit(reply_speak())
    assert tts.started.wait(5)
    answered = threading.Thread(target=ask, args=(proto, board_synth(board)))
    answered.start()
    wait_for(lambda: len(tts.calls) == 2)
    tts.gate.set()
    answered.join(5)

    assert not tts_audio(board)
    assert not os.path.exists(tts.files[1]), "the failed request's own file was left behind"


def _private_get_tts(cache_dir, transform=None):
    """Call ``get_tts`` while the shared synthesis of the sentence is still
    running, so the call synthesises into a file of its own."""
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_join_timeout": 0.2, "tts_synth_concurrency": 2})
    if transform is not None:
        proto.tts_transformers = MagicMock(plugins=[object()])
        proto.tts_transformers.transform.side_effect = transform
    proto.agent_protocol.bus.emit(reply_speak())
    assert tts.started.wait(5)
    result: dict = {}

    def call():
        try:
            result["path"] = proto.get_tts(board_synth(board))
        except Exception as e:
            result["error"] = e

    caller = threading.Thread(target=call)
    caller.start()
    wait_for(lambda: len(tts.calls) == 2)
    tts.gate.set()
    caller.join(5)
    wait_for(lambda: proto._prefetch_pending == 0)
    return proto, tts, result


def test_get_tts_hands_a_private_file_to_its_caller(cache_dir):
    proto, tts, result = _private_get_tts(cache_dir)

    assert result["path"] == tts.files[1]
    assert os.path.exists(result["path"]), "the caller's file was deleted"
    assert proto._private_wavs == {}, "a file handed to the caller is still tracked"


def test_get_tts_deletes_a_private_file_when_the_transformer_fails(cache_dir):
    def explode(path):
        raise RuntimeError("transformer failed")

    proto, tts, result = _private_get_tts(cache_dir, transform=explode)

    assert isinstance(result.get("error"), RuntimeError)
    assert not os.path.exists(tts.files[1]), "the private file outlived a failed transformation"
    assert proto._private_wavs == {}
    assert os.path.exists(tts.files[0]), "the shared cache file was deleted"


def test_get_tts_deletes_a_private_file_once_transformed(cache_dir, tmp_path):
    out = tmp_path / "transformed.wav"

    def transform(path):
        out.write_bytes(open(path, "rb").read())
        return str(out), {}

    proto, tts, result = _private_get_tts(cache_dir, transform=transform)

    assert result["path"] == str(out)
    assert not os.path.exists(tts.files[1]), "the private source outlived its transformed copy"
    assert proto._private_wavs == {}


def test_prefetch_transforms_the_sentence_in_the_language_the_request_will_use(cache_dir):
    """A French reply to a client whose session is English: the client's
    speak:synth, without data.lang, runs the dialog transformers in English.
    The prefetch must too, or it synthesises a different sentence and the
    request misses it."""
    tts = CountingTTS(cache_dir)
    board = Client(lang="en-US")
    proto = make_protocol(tts, [board])
    proto.dialog_transformers = MagicMock()
    proto.dialog_transformers.transform.side_effect = \
        lambda utterance, ctx: (f"{utterance} [{ctx['lang'].lower()}]", {})

    proto.agent_protocol.bus.emit(reply_speak(lang="fr-FR"))
    wait_for(lambda: proto._prefetch_pending == 0)
    request = board_synth(board)
    request.data.pop("lang")
    ask(proto, request)

    assert [c[0] for c in tts.calls] == [f"{SENTENCE} [en-us]"]


def test_prefetch_uses_the_language_a_client_puts_in_its_requests(cache_dir):
    """A client that tags each speak:synth with data.lang: once it has asked,
    the prefetch transforms its sentences in that language."""
    tts = CountingTTS(cache_dir)
    board = Client(lang="en-US")
    proto = make_protocol(tts, [board])
    proto.dialog_transformers = MagicMock()
    proto.dialog_transformers.transform.side_effect = \
        lambda utterance, ctx: (f"{utterance} [{ctx['lang'].lower()}]", {})

    ask(proto, board_synth(board, utterance="Bonjour.", lang="fr-FR"))
    proto.agent_protocol.bus.emit(reply_speak(lang="en-US"))
    wait_for(lambda: proto._prefetch_pending == 0)
    ask(proto, board_synth(board, lang="fr-FR"))

    assert [c[0] for c in tts.calls] == ["Bonjour. [fr-fr]", f"{SENTENCE} [fr-fr]"]


def test_answers_leave_in_the_order_the_client_asked(cache_dir):
    """The second sentence is ready first (the first is still being
    synthesised). The satellite plays audio in arrival order, so the
    second answer waits for the first."""
    tts = CountingTTS(cache_dir)
    tts.holds["One."] = threading.Event()
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_synth_concurrency": 2})

    proto.agent_protocol.bus.emit(reply_speak(utterance="One."))
    proto.agent_protocol.bus.emit(reply_speak(utterance="Two."))
    wait_for(lambda: len(tts.calls) == 2)
    wait_for(lambda: proto._prefetch_pending == 1)  # "Two." is done

    first = threading.Thread(target=ask,
                             args=(proto, board_synth(board, utterance="One."),))
    first.start()
    time.sleep(0.1)
    second = threading.Thread(target=ask,
                              args=(proto, board_synth(board, utterance="Two."),))
    second.start()
    time.sleep(0.2)
    assert not tts_audio(board), "the second answer left before the first"

    tts.holds["One."].set()
    first.join(5)
    second.join(5)
    assert [a.metadata["utterance"] for a in tts_audio(board)] == ["One.", "Two."]
    assert proto._synth_turns == {}, "a finished client's turns were kept"


def test_a_failed_answer_does_not_block_the_next_one(cache_dir):
    tts = CountingTTS(cache_dir, fail_first=True)
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_prefetch": False})

    ask(proto, board_synth(board, utterance="One."))  # its synthesis raises
    start = time.monotonic()
    ask(proto, board_synth(board, utterance="Two."))

    assert time.monotonic() - start < 1
    assert [a.metadata["utterance"] for a in tts_audio(board)] == ["Two."]


def test_the_bus_thread_is_free_while_a_sentence_is_synthesised(cache_dir):
    """The agent bus calls handlers one at a time on the thread that forwards
    every bus message to the clients. A speak:synth must not hold it for the
    synthesis: the reply's next sentence would neither reach the client nor
    start its prefetch until this one was done."""
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_prefetch": False})

    start = time.monotonic()
    proto.handle_speak_synth(board_synth(board, utterance="One."))
    held = time.monotonic() - start
    assert tts.started.wait(5)

    assert held < 0.5, f"the bus thread was held {held:.2f}s"
    assert not tts_audio(board)
    tts.gate.set()
    wait_for(lambda: len(tts_audio(board)) == 1)


def test_an_answer_handed_back_by_a_failing_pool_is_answered_once(cache_dir):
    """ThreadPoolExecutor.submit() can queue the job and then raise (its
    thread failed to start). The request is answered on the bus thread, and
    the queued job, when it runs, must not answer it a second time."""
    tts = CountingTTS(cache_dir)
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_prefetch": False})
    queued = []

    class FlakyPool:
        def submit(self, fn, *args):
            queued.append((fn, args))
            raise RuntimeError("can't start new thread")

    proto._ensure_synth_state()
    proto._answer_pool = FlakyPool()
    ask(proto, board_synth(board))
    for fn, args in queued:
        fn(*args)

    assert len(tts_audio(board)) == 1
    assert proto._answers_pending == 0


def test_the_learned_languages_follow_the_order_of_the_requests(cache_dir):
    """Answer threads may run in any order; the languages the next prefetch
    uses are those of the client's latest request."""
    tts = CountingTTS(cache_dir)
    board = Client(lang="en-US")
    proto = make_protocol(tts, [board])
    proto._answer_speak_synth = lambda *args, **kwargs: None  # threads that never got to run

    english = board_synth(board, utterance="Hello.", lang="en-US")
    english.context["session"]["lang"] = "en-US"
    french = board_synth(board, utterance="Bonjour.", lang="fr-FR")
    french.context["session"]["lang"] = "fr-FR"
    proto.handle_speak_synth(english)
    proto.handle_speak_synth(french)

    assert proto._synth_langs[board.peer] == ("fr-FR", "fr-FR")


def test_answers_waiting_for_their_turn_do_not_hold_answer_threads(cache_dir):
    """The board's first sentence is still being synthesised and its next
    four are ready. They wait for their turn without holding a thread, so
    another client's request is answered meanwhile."""
    tts = CountingTTS(cache_dir)
    tts.holds["One."] = threading.Event()
    board, phone = Client(), Client(peer="Zoé Bérubé's speaker::2")
    proto = make_protocol(tts, [board, phone], config={"tts_synth_concurrency": 8})
    sentences = ("One.", "Two.", "Three.", "Four.", "Five.")

    for sentence in sentences:
        proto.agent_protocol.bus.emit(reply_speak(utterance=sentence))
    wait_for(lambda: len(tts.calls) == 5 and proto._prefetch_pending == 1)
    for sentence in sentences:
        proto.handle_speak_synth(board_synth(board, utterance=sentence))
    time.sleep(0.2)
    ask(proto, board_synth(phone, utterance="Quelle heure est-il ?"), timeout=3)

    assert len(tts_audio(phone)) == 1
    assert not tts_audio(board), "the board's later sentences left before its first"
    tts.holds["One."].set()
    wait_for(lambda: len(tts_audio(board)) == 5)
    assert [a.metadata["utterance"] for a in tts_audio(board)] == list(sentences)


def test_an_answer_owed_past_its_deadline_lets_the_next_ones_go(cache_dir):
    tts = CountingTTS(cache_dir)
    tts.holds["One."] = threading.Event()
    board = Client()
    proto = make_protocol(tts, [board], config={"tts_synth_concurrency": 2,
                                                 "tts_join_timeout": 0.3})

    for sentence in ("One.", "Two."):
        proto.agent_protocol.bus.emit(reply_speak(utterance=sentence))
    wait_for(lambda: len(tts.calls) == 2)
    proto.handle_speak_synth(board_synth(board, utterance="One."))
    proto.handle_speak_synth(board_synth(board, utterance="Two."))
    wait_for(lambda: len(tts_audio(board)) == 1, timeout=3)
    assert tts_audio(board)[0].metadata["utterance"] == "Two."

    tts.holds["One."].set()
    wait_for(lambda: len(tts_audio(board)) == 2)
    assert board.peer not in proto._synth_turns
