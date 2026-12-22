"""Binary STT and the transport thread.

hivemind-core calls ``handle_binary_message`` on the transport thread, which
reads and writes every connection of the server. A transcription request is
handed to the STT thread and the transport goes on. A handle request makes the
transport wait, so the utterance reaches the agent bus before anything the peer
sent after it (HIVEMIND-BRIDGE-1 §6).
"""
import threading
import time
from unittest.mock import MagicMock

from hivemind_bus_client.message import HiveMessageType

from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol, STT_MAX_PENDING

PCM = b"\x00\x01" * 1600  # 0.1 s


class HeldSTT:
    """An STT whose transcription waits on ``gate``, and can fail."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.gate.set()
        self.calls: list = []
        self.fail = False

    def transcribe(self, audio, lang=None):
        self.calls.append(audio.frame_data)
        assert self.gate.wait(10), "test gate never opened"
        if self.fail:
            raise ConnectionError("the STT server answered 503")
        return [(f"words {len(self.calls)}", 1.0)]


def make_protocol(stt: HeldSTT) -> AudioBinaryProtocol:
    proto = object.__new__(AudioBinaryProtocol)
    proto.listeners = {}
    proto.plugins = MagicMock()
    proto.plugins.stt = stt
    proto.hm_protocol = MagicMock()
    proto.transform_audio = lambda audio: (audio, {})
    proto.transform_utterances = lambda utts, lang: (utts, {})
    proto.metadata_transformers = MagicMock()
    proto.metadata_transformers.transform = lambda ctx: ctx
    return proto


def make_client(peer: str = "Zoé Bérubé's board::1") -> MagicMock:
    client = MagicMock()
    client.peer = peer
    client.sent = []
    client.send = client.sent.append
    return client


def bus_replies(client, msg_type: str) -> list:
    return [m.payload for m in client.sent
            if m.msg_type == HiveMessageType.BUS and m.payload.msg_type == msg_type]


def returns_within(fn, seconds: float) -> bool:
    """Run ``fn`` the way the transport thread would; True if it returned in time."""
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


def test_the_transport_thread_is_free_while_a_transcription_runs():
    stt = HeldSTT()
    stt.gate.clear()
    proto, board = make_protocol(stt), make_client()

    assert returns_within(
        lambda: proto.handle_stt_transcribe_request(PCM, 16000, 2, "fr-fr", board), 1.0), \
        "the transport thread waited for the STT"
    assert not board.sent, "answered before the STT finished"

    transport = threading.Thread(
        target=proto.handle_stt_handle_request, args=(PCM, 16000, 2, "fr-fr", board), daemon=True)
    transport.start()
    transport.join(0.3)
    assert transport.is_alive(), "the transport would read the peer's next message before this utterance"

    stt.gate.set()
    transport.join(5)
    assert not transport.is_alive()
    proto._stt_worker().join()
    (reply,) = bus_replies(board, "recognizer_loop:transcribe.response")
    assert reply.data["transcriptions"][0][0] == "words 1"
    assert reply.data["lang"] == "fr-fr"
    injected = proto.hm_protocol.handle_inject_agent_msg.call_args[0][0]
    assert injected.data["utterances"] == ["words 2"]


def test_a_client_gets_its_transcriptions_in_the_order_it_sent_them():
    stt = HeldSTT()
    stt.gate.clear()
    proto, board = make_protocol(stt), make_client()

    for _ in range(3):
        proto.handle_stt_transcribe_request(PCM, 16000, 2, "en-us", board)
    stt.gate.set()
    proto._stt_worker().join()

    texts = [r.data["transcriptions"][0][0]
             for r in bus_replies(board, "recognizer_loop:transcribe.response")]
    assert texts == ["words 1", "words 2", "words 3"]


def test_a_failed_transcription_is_answered_and_does_not_raise():
    """The exception used to reach hivemind-core's dispatcher, which closes
    the connection (1011): the satellite reconnected instead of hearing
    that nothing was understood."""
    stt = HeldSTT()
    stt.fail = True
    proto, board = make_protocol(stt), make_client()

    proto.handle_stt_transcribe_request(PCM, 16000, 2, "en-us", board)
    proto.handle_stt_handle_request(PCM, 16000, 2, "en-us", board)
    proto._stt_worker().join()

    (reply,) = bus_replies(board, "recognizer_loop:transcribe.response")
    assert reply.data["transcriptions"] == []
    assert reply.data["error"] == "stt_failed"
    (unknown,) = bus_replies(board, "recognizer_loop:speech.recognition.unknown")
    assert unknown.data["error"] == "stt_failed"
    assert not proto.hm_protocol.handle_inject_agent_msg.called


def test_a_peer_can_not_queue_unbounded_audio():
    """Past STT_MAX_PENDING waiting requests the transport thread blocks, as
    it did when it ran the STT itself."""
    stt = HeldSTT()
    stt.gate.clear()
    proto, board = make_protocol(stt), make_client()

    proto.handle_stt_transcribe_request(PCM, 16000, 2, "en-us", board)
    deadline = time.monotonic() + 5
    while not stt.calls and time.monotonic() < deadline:
        time.sleep(0.01)  # the first one is being transcribed
    for _ in range(STT_MAX_PENDING):
        assert returns_within(
            lambda: proto.handle_stt_transcribe_request(PCM, 16000, 2, "en-us", board), 1.0)
    transport = threading.Thread(
        target=proto.handle_stt_transcribe_request, args=(PCM, 16000, 2, "en-us", board), daemon=True)
    transport.start()
    transport.join(0.3)
    assert transport.is_alive(), "the queue of waiting STT requests is unbounded"

    stt.gate.set()
    transport.join(5)  # its request is queued once the first one is taken
    proto._stt_worker().join()
    assert len(bus_replies(board, "recognizer_loop:transcribe.response")) == STT_MAX_PENDING + 2


def test_a_handle_request_on_a_full_queue_waits_and_then_returns():
    stt = HeldSTT()
    stt.gate.clear()
    proto, board = make_protocol(stt), make_client()
    order: list = []
    board.send = lambda m: order.append("reply")
    proto.hm_protocol.handle_inject_agent_msg = lambda m, c: order.append("utterance")

    proto.handle_stt_transcribe_request(PCM, 16000, 2, "en-us", board)
    deadline = time.monotonic() + 5
    while not stt.calls and time.monotonic() < deadline:
        time.sleep(0.01)  # the first one is being transcribed
    for _ in range(STT_MAX_PENDING):
        proto.handle_stt_transcribe_request(PCM, 16000, 2, "en-us", board)

    transport = threading.Thread(
        target=proto.handle_stt_handle_request, args=(PCM, 16000, 2, "en-us", board), daemon=True)
    transport.start()
    transport.join(0.3)
    assert transport.is_alive()

    stt.gate.set()
    transport.join(5)
    assert not transport.is_alive(), "the handle request never returned"
    assert order == ["reply"] * (STT_MAX_PENDING + 1) + ["utterance"]
