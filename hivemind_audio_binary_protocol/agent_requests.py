"""Audio requests that a client sends as ordinary messages, run off the transport thread.

hivemind-core offers each message of a client to
``AudioBinaryProtocol.handle_agent_message`` before it emits the message on the
agent bus. ``AgentRequests`` takes the audio requests, so an OVOS service on the
same bus does not answer them a second time.
"""
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, Tuple

from hivemind_bus_client.message import HiveMessage, HiveMessageType
from hivemind_core.protocol import HiveMindClientConnection
from ovos_bus_client.message import Message
from ovos_spec_tools.messages import SpecMessage
from ovos_utils.log import LOG

#: Size of the requests in one queue that may wait. A long answer is one speech
#: request for each sentence, and a satellite drops a sentence that fails, so the
#: number of requests has no limit. A request over the limit fails at once: the
#: thread that offers it serves every client, so it can not wait for free space.
MAX_WAITING_BYTES = 16 * 1024 * 1024

UNKNOWN = "recognizer_loop:speech.recognition.unknown"


def b64_speech_answer(request_type: str) -> str:
    """The type of the answer to a request for base64 speech, in the namespace of the request."""
    if request_type == SpecMessage.SPEAK_B64:
        return SpecMessage.AUDIO_SPEECH.value
    return "speak:b64_audio.response"


@dataclass
class _Queue:
    """The requests of one connection that wait, with their sizes."""
    requests: Deque[Tuple[Message, int]] = field(default_factory=deque)
    waiting_bytes: int = 0


class AgentRequests:
    """Runs the audio requests of each client in the order they came.

    Each client has two queues, one for STT and one for speech: a satellite asks
    for a whole answer at once, and what the user says next must not wait for it.
    """

    def __init__(self, host: Any) -> None:
        """
        Args:
            host: The ``AudioBinaryProtocol`` that owns this helper.
        """
        self._host = host
        self._stt = ("recognizer_loop:b64_audio", "recognizer_loop:b64_transcribe")
        self._handlers: Dict[str, Callable[[Message, HiveMindClientConnection], None]] = {
            "recognizer_loop:b64_audio": host.handle_audio_b64,
            "recognizer_loop:b64_transcribe": host.handle_transcribe_b64,
            "speak:b64_audio": host.handle_speak_b64,
            SpecMessage.SPEAK_B64.value: host.handle_speak_b64,
            "speak:synth": host.handle_speak_synth}
        #: By the ``id`` of the connection and by STT or not. A key is here while its
        #: thread runs, and the thread holds the connection. The peer name is no key:
        #: the next connection of a client can have the same one.
        self._queues: Dict[Tuple[int, bool], _Queue] = {}
        self._lock = threading.Lock()
        # an STT plugin does not have to be thread-safe
        self._stt_lock = threading.Lock()

    def take(self, message: Message, client: HiveMindClientConnection) -> bool:
        """Queue ``message`` when it is an audio request, and return at once.

        Returns:
            bool: True when this plugin answers the message.
        """
        if message.msg_type not in self._handlers:
            return False
        size = len(message.serialize())
        is_stt = message.msg_type in self._stt
        with self._lock:
            queue = self._queues.get((id(client), is_stt))
            if queue is None:
                queue = _Queue()
                threading.Thread(target=self._run, args=(client, is_stt, queue),
                                 name="agent-requests", daemon=True).start()
                self._queues[id(client), is_stt] = queue
            if not queue.requests or queue.waiting_bytes + size <= MAX_WAITING_BYTES:
                queue.requests.append((message, size))
                queue.waiting_bytes += size
                return True
        LOG.error(f"the audio requests of {client.peer} that wait are too large, refusing "
                  f"'{message.msg_type}'")
        client.send(HiveMessage(HiveMessageType.BUS, self._failed(message)))
        return True

    def _run(self, client: HiveMindClientConnection, is_stt: bool, queue: _Queue) -> None:
        while True:
            with self._lock:
                if not queue.requests:
                    del self._queues[id(client), is_stt]
                    return
                message, size = queue.requests.popleft()
                queue.waiting_bytes -= size
            try:
                if not self._has_use(message, client):
                    continue
                if is_stt:
                    with self._stt_lock:
                        self._handlers[message.msg_type](message, client)
                else:
                    self._handlers[message.msg_type](message, client)
            except BaseException as e:  # SystemExit from a plugin would end the thread
                LOG.exception(f"'{message.msg_type}' of {client.peer} failed: {e!r}")

    def _has_use(self, message: Message, client: HiveMindClientConnection) -> bool:
        """False when the client left, but its speech for the agent is still a command."""
        if self._host.is_connected(client):
            return True
        return (message.msg_type == "recognizer_loop:b64_audio"
                and not self._host.is_revoked(client))

    @staticmethod
    def _failed(message: Message) -> Message:
        """The answer to a request that was not run, as its handler answers a failure."""
        no_speech = (b64_speech_answer(message.msg_type), {**message.data, "audio": None})
        answers: Dict[str, Tuple[str, Dict[str, Any]]] = {
            "recognizer_loop:b64_audio": (UNKNOWN, {"error": "stt_failed"}),
            "recognizer_loop:b64_transcribe": (
                "recognizer_loop:b64_transcribe.response",
                {"lang": message.data.get("lang"), "transcriptions": [], "error": "stt_failed"}),
            "speak:b64_audio": no_speech,
            SpecMessage.SPEAK_B64.value: no_speech,
            "speak:synth": ("speak:synth.error", {"utterance": message.data.get("utterance")})}
        return message.reply(*answers[message.msg_type])
