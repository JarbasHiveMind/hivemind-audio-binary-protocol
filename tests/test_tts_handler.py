"""``TTSHandler`` used on its own, with a small host, and through the protocol's delegates."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace


from hivemind_audio_binary_protocol.tts_handler import TTSHandler
from tests.test_tts_prefetch_small import (CountingTTS, Client, OTHER, PEER, SENTENCE, cache_dir,  # noqa: F401
                                           make_protocol, speak, synth, wait_for)


class Host:
    """The few things a ``TTSHandler`` asks of its protocol."""

    def __init__(self, tts: CountingTTS, client: Client) -> None:
        self.plugins = SimpleNamespace(tts=tts)
        self.hm_protocol = SimpleNamespace(clients={PEER: client})
        self.transformed: list = []
        self.dialog_transformers = SimpleNamespace(plugins=[])

    def transform_tts_audio(self, wav: str) -> str:
        self.transformed.append(wav)
        return wav


def test_prefetch_then_get_tts_runs_the_engine_once(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    host = Host(tts, Client())
    handler = TTSHandler(host)
    tts.gate.clear()
    handler.prefetch(speak())
    wait_for(lambda: tts.calls)  # running, held open
    answered = []
    asker = threading.Thread(target=lambda: answered.append(handler.get_tts(synth())))
    asker.start()
    asker.join(0.2)
    assert asker.is_alive()  # it waits for the running synthesis
    tts.gate.set()
    asker.join(10)
    assert tts.calls == [SENTENCE]
    assert host.transformed == answered
    wait_for(lambda: not handler.synths)


def test_prefetch_ignores_a_peer_that_cannot_ask_for_audio(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    handler = TTSHandler(Host(tts, Client(allowed=("recognizer_loop:b64_transcribe",))))
    handler.prefetch(speak())
    assert not handler.synths and not tts.calls


def test_prefetch_twice_queues_one_synthesis(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    handler = TTSHandler(Host(tts, Client()))
    handler.prefetch(speak())
    handler.prefetch(speak())
    wait_for(lambda: tts.calls)
    assert len(handler.synths) == 1
    tts.gate.set()
    wait_for(lambda: not handler.synths)
    assert tts.calls == [SENTENCE]


def test_queued_prefetch_is_cancelled_and_done_by_the_asker(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    tts.gate.clear()
    handler = TTSHandler(Host(tts, Client()))
    handler.prefetch(speak())  # running, holds the one worker
    wait_for(lambda: tts.calls)
    handler.prefetch(speak(OTHER))  # queued behind it
    answered = []
    asker = threading.Thread(target=lambda: answered.append(handler.get_tts(synth(OTHER))))
    asker.start()
    wait_for(lambda: len(handler.synths) == 1)  # the queued prefetch is cancelled
    time.sleep(0.1)
    assert tts.calls == [SENTENCE]  # the asker waits for the engine
    tts.gate.set()
    asker.join(10)
    assert answered and tts.calls == [SENTENCE, OTHER]


def test_get_tts_without_prefetch_synthesises_directly(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    handler = TTSHandler(Host(tts, Client()))
    handler.get_tts(synth())
    assert tts.calls == [SENTENCE]
    assert not handler.synths


def test_protocol_delegates_to_its_handler(cache_dir: str) -> None:  # noqa: F811
    tts = CountingTTS(cache_dir)
    proto = make_protocol(tts, Client(), prefetch=False)
    assert isinstance(proto.tts_handler, TTSHandler)
    assert proto.tts_handler is proto.tts_handler
    proto.handle_speak_prefetch(speak())
    wait_for(lambda: tts.calls)
    proto.get_tts(synth())
    assert tts.calls == [SENTENCE]


def test_a_hung_and_a_queued_prefetch_do_not_hold_the_process_at_exit(tmp_path) -> None:
    script = f"""
import sys, time
from unittest.mock import MagicMock
from hivemind_audio_binary_protocol.tts_handler import TTSHandler

class Ctxt:
    tts_id = "hung"

host = MagicMock()
host.hm_protocol.clients = {{"peer": object()}}
host.plugins.tts.enable_cache = False
host.plugins.tts.synth = lambda *a: time.sleep(600)
handler = TTSHandler(host)
handler.synth_ahead("hangs", Ctxt(), ["peer"])
handler.synth_ahead("queued", Ctxt(), ["peer"])
time.sleep(0.5)
print("leaving", flush=True)
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).parents[1], env=os.environ,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "leaving" in done.stdout, done.stderr
