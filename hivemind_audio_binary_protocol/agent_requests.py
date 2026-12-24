"""Audio requests that a client sends as ordinary messages, run off the transport thread.

hivemind-core offers each message of a client to
``AudioBinaryProtocol.handle_agent_message`` before it emits the message on the
agent bus. ``AgentRequests`` takes the audio requests, so an OVOS service on the
same bus does not answer them a second time.
"""
import threading
from collections import deque
from typing import Any, Callable, Deque, Dict, Tuple

from hivemind_bus_client.message import HiveMessage, HiveMessageType
from hivemind_core.protocol import HiveMindClientConnection
from ovos_bus_client.message import Message
from ovos_utils.log import LOG

#: Size of the requests in one queue that may wait. A long answer is one speech
#: request for each sentence, and a satellite drops a sentence that fails, so the
#: number of requests has no limit. A request over the limit fails at once: the
#: thread that offers it serves every client, so it can not wait for free space.
MAX_WAITING_BYTES = 16 * 1024 * 1024

UNKNOWN = "recognizer_loop:speech.recognition.unknown"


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
        self._stt: Dict[str, Callable[[Message], None]] = {
            "recognizer_loop:b64_audio": host.handle_audio_b64,
            "recognizer_loop:b64_transcribe": host.handle_transcribe_b64}
        self._handlers = {**self._stt,
                          "speak:b64_audio": host.handle_speak_b64,
                          "speak:synth": host.handle_speak_synth}
        #: Requests that wait and their sizes, by peer and by STT or not. A key is
        #: here while its thread runs.
        self._waiting: Dict[Tuple[str, bool], Deque[Tuple[Message, int]]] = {}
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
        key = (client.peer, message.msg_type in self._stt)
        with self._lock:
            waiting = self._waiting.get(key)
            if waiting is None:
                waiting = deque([(message, size)])
                threading.Thread(target=self._run, args=(*key, waiting),
                                 name="agent-requests", daemon=True).start()
                self._waiting[key] = waiting
                return True
            if not waiting or sum(s for _, s in waiting) + size <= MAX_WAITING_BYTES:
                waiting.append((message, size))
                return True
        LOG.error(f"the audio requests of {client.peer} that wait are too large, refusing "
                  f"'{message.msg_type}'")
        client.send(HiveMessage(HiveMessageType.BUS, self._failed(message)))
        return True

    def _run(self, peer: str, is_stt: bool, waiting: Deque[Tuple[Message, int]]) -> None:
        while True:
            with self._lock:
                if not waiting:
                    del self._waiting[peer, is_stt]
                    return
                message, _ = waiting.popleft()
            # the client left, so only its speech for the agent still has a use
            if (peer not in self._host.hm_protocol.clients
                    and message.msg_type != "recognizer_loop:b64_audio"):
                continue
            try:
                if is_stt:
                    with self._stt_lock:
                        self._handlers[message.msg_type](message)
                else:
                    self._handlers[message.msg_type](message)
            except Exception as e:
                LOG.exception(f"'{message.msg_type}' of {peer} failed: {e}")

    @staticmethod
    def _failed(message: Message) -> Message:
        """The answer to a request that was not run, as its handler answers a failure."""
        answers: Dict[str, Tuple[str, Dict[str, Any]]] = {
            "recognizer_loop:b64_audio": (UNKNOWN, {"error": "stt_failed"}),
            "recognizer_loop:b64_transcribe": (
                "recognizer_loop:b64_transcribe.response",
                {"lang": message.data.get("lang"), "transcriptions": [], "error": "stt_failed"}),
            "speak:b64_audio": ("speak:b64_audio.response", {**message.data, "audio": None}),
            "speak:synth": ("speak:synth.error", {"utterance": message.data.get("utterance")})}
        return message.reply(*answers[message.msg_type])
