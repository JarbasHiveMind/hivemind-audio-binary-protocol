"""``ASRHandler`` and ``SerialWorker`` used on their own, with a small host, and through the protocol's delegates."""
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from hivemind_audio_binary_protocol.asr_handler import ASRHandler, SerialWorker
from hivemind_audio_binary_protocol.protocol import AudioBinaryProtocol
from tests.test_stt_off_transport import PCM, HeldSTT, bus_replies, make_client, make_protocol


class Host:
    """The few things an ``ASRHandler`` asks of its protocol."""

    def __init__(self, stt: HeldSTT) -> None:
        self.plugins = SimpleNamespace(stt=stt)
        self.hm_protocol = MagicMock()
        self.metadata_transformers = SimpleNamespace(transform=lambda ctx: ctx)
        self.rejected: list = []

    def accepts_audio_format(self, sample_rate, sample_width, client) -> bool:
        if (sample_rate, sample_width) == (16000, 2):
            return True
        self.rejected.append((sample_rate, sample_width))
        return False

    def transform_audio(self, audio):
        return audio, {}

    def transform_utterances(self, utterances, lang):
        return utterances, {}


def test_serial_worker_runs_jobs_in_order_and_survives_a_failing_job() -> None:
    worker = SerialWorker("test-worker", max_pending=4)
    ran: list = []
    worker.submit(lambda: ran.append(1))
    worker.submit(lambda: 1 / 0)
    worker.submit(lambda: ran.append(2))
    worker.join()
    assert ran == [1, 2]


def test_a_job_that_exits_releases_its_waiter_and_leaves_the_worker_running() -> None:
    worker = SerialWorker("test-worker")
    ran: list = []

    def leave() -> None:
        raise SystemExit("a plugin called sys.exit")

    assert worker.submit(leave).wait(5)
    assert worker.submit(lambda: ran.append(1)).wait(5)
    assert ran == [1]


def test_handler_transcribes_and_replies_off_the_calling_thread() -> None:
    stt = HeldSTT()
    stt.gate.clear()
    handler = ASRHandler(Host(stt))
    client = make_client()
    handler.handle_transcribe_request(PCM, 16000, 2, "fr-fr", client)  # returns while the STT is held
    assert not client.sent
    stt.gate.set()
    handler.worker.join()
    reply, = bus_replies(client, "recognizer_loop:transcribe.response")
    assert reply.data["transcriptions"] == [("words 1", 1.0)] and reply.data["lang"] == "fr-fr"


def test_handler_injects_the_utterance_for_the_client() -> None:
    host = Host(HeldSTT())
    handler = ASRHandler(host)
    client = make_client()
    handler.handle_handle_request(PCM, 16000, 2, "fr-fr", client)
    handler.worker.join()
    (msg, sent_to), _ = host.hm_protocol.handle_inject_agent_msg.call_args
    assert msg.msg_type == "recognizer_loop:utterance" and msg.data["utterances"] == ["words 1"]
    assert sent_to is client


def test_handler_tells_the_peer_when_the_stt_fails() -> None:
    stt = HeldSTT()
    stt.fail = True
    handler = ASRHandler(Host(stt))
    client = make_client()
    handler.handle_transcribe_request(PCM, 16000, 2, "fr-fr", client)
    handler.handle_handle_request(PCM, 16000, 2, "fr-fr", client)
    handler.worker.join()
    assert bus_replies(client, "recognizer_loop:transcribe.response")[0].data["error"] == "stt_failed"
    assert bus_replies(client, "recognizer_loop:speech.recognition.unknown")[0].data["error"] == "stt_failed"


def test_handler_does_not_queue_a_refused_format() -> None:
    stt = HeldSTT()
    host = Host(stt)
    handler = ASRHandler(host)
    handler.handle_transcribe_request(PCM, 44100, 2, "fr-fr", make_client())
    handler.worker.join()
    assert host.rejected == [(44100, 2)] and not stt.calls


def test_one_worker_per_handler_and_per_protocol() -> None:
    handler = ASRHandler(Host(HeldSTT()))
    assert handler.worker is handler.worker
    proto = make_protocol(HeldSTT())
    assert isinstance(proto.asr_handler, ASRHandler) and proto.asr_handler is proto.asr_handler
    assert proto._stt_worker() is proto.asr_handler.worker
    assert isinstance(proto, AudioBinaryProtocol)


def test_hooks_see_a_transcribe_request_before_it_is_queued_and_its_words_after_the_reply() -> None:
    stt = HeldSTT()
    stt.gate.clear()
    handler = ASRHandler(Host(stt))
    client = make_client()
    seen: list = []
    handler.on_transcribe_request = lambda c: seen.append(("request", c, threading.current_thread().name))
    handler.on_transcribed = lambda c, tx: seen.append(("words", tx, len(client.sent)))
    handler.handle_transcribe_request(PCM, 16000, 2, "fr-fr", client)
    assert seen == [("request", client, threading.current_thread().name)]  # on the caller, STT still held
    stt.gate.set()
    handler.worker.join()
    assert seen[1:] == [("words", [("words 1", 1.0)], 1)]  # after the reply left


def test_hooks_are_not_called_for_a_refused_format_or_a_handle_request() -> None:
    handler = ASRHandler(Host(HeldSTT()))
    called: list = []
    handler.on_transcribe_request = lambda c: called.append("request")
    handler.on_transcribed = lambda c, tx: called.append("words")
    handler.handle_transcribe_request(PCM, 44100, 2, "fr-fr", make_client())
    handler.handle_handle_request(PCM, 16000, 2, "fr-fr", make_client())
    handler.worker.join()
    assert called == []


def test_a_failing_on_transcribed_hook_does_not_send_a_second_answer() -> None:
    handler = ASRHandler(Host(HeldSTT()))
    client = make_client()

    def boom(c, tx) -> None:
        raise RuntimeError("the hook failed")

    handler.on_transcribed = boom
    handler.handle_transcribe_request(PCM, 16000, 2, "fr-fr", client)
    handler.worker.join()
    replies = bus_replies(client, "recognizer_loop:transcribe.response")
    assert len(replies) == 1 and "error" not in replies[0].data and replies[0].data["transcriptions"]


def test_a_failing_on_transcribe_request_hook_does_not_lose_the_request() -> None:
    handler = ASRHandler(Host(HeldSTT()))
    client = make_client()

    def boom(c) -> None:
        raise RuntimeError("the hook failed")

    handler.on_transcribe_request = boom
    handler.handle_transcribe_request(PCM, 16000, 2, "fr-fr", client)
    handler.worker.join()
    reply, = bus_replies(client, "recognizer_loop:transcribe.response")
    assert reply.data["transcriptions"]
