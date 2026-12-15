"""Hub-started skills: begin a read-only answer while the satellite is still confirming the question.

A thin satellite (a Thalovant Mini) asks for the words with a ``stt:transcribe`` upload, waits until it is sure
the person has stopped (a window of quiet), and only then sends the question itself
(``recognizer_loop:utterance``). The hub's intent match, the skill, and the reply's TTS all start after that
round trip. This module starts them earlier, when the words exist, for the intents that are safe to run twice
or to throw away, and holds the reply until the satellite's own question arrives with the same words.

The rules that make it safe, each with a test in ``tests/test_early_skill.py``:

* It is off unless ``early_skill`` is set, and starts nothing unless ``early_skill_allow`` names the intents
  (``fnmatch`` patterns on ``skill_id`` or ``skill_id:intent``). Nothing is allowed by default.
* The intent is asked first with ``intent.service.intent.get``, which never runs a handler. Only an intent on
  the allow list is started; any other, and "no match", leaves the turn to the satellite's own question.
* The satellite's own question is fingerprinted (the words and everything in its context except the request
  ids, so its place, region, units and session). The early run is adopted only if the fingerprint equals the
  one the early run was started with. Any difference, or no question within ``early_skill_ttl_ms``, drops the
  early run's replies; nothing it produced reaches the satellite.
* Until then every bus message the early run produces for the satellite is held, not sent. After adoption the
  held messages and the later ones are sent with the question's own request ids, in order.
* A satellite that has not asked before on this connection has no context to copy, so its first question is
  never started early.

The reply's TTS prefetch (``AudioBinaryProtocol.handle_speak_prefetch``) listens to the agent bus, not to the
hold, so the sentence is being synthesised while the question is on its way. That is the saving.

Nothing in this module logs or stores the person's words: logs carry ids, counts and reasons.
"""
import copy
import fnmatch
import hashlib
import json
import re
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from hivemind_bus_client.message import HiveMessage, HiveMessageType
from hivemind_core.protocol import HiveMindClientConnection
from ovos_bus_client.message import Message
from ovos_utils.log import LOG

#: The satellite's question, as the satellite sends it and as the early run is started.
UTTERANCE_MSG_TYPE = "recognizer_loop:utterance"
#: The read-only probe of ovos-core's intent service: it answers which intent would match, and runs nothing.
PROBE_MSG_TYPE = "intent.service.intent.get"
PROBE_REPLY_TYPE = "intent.service.intent.reply"
#: The last message of a turn on the agent bus.
HANDLED_MSG_TYPE = "ovos.utterance.handled"
#: Start of every request id the early runs use, so a log line or a trace says what a message belonged to.
EARLY_ID_PREFIX = "early-"

#: How long an early run waits for the satellite's question (seconds).
DEFAULT_TTL_SECONDS = 4.0
#: How long the intent probe may take before the turn is left to the satellite's question (seconds).
DEFAULT_PROBE_SECONDS = 0.5
#: How long the ids of a dropped early run keep their late messages from reaching the satellite (seconds).
TOMBSTONE_SECONDS = 30.0
#: How long an adopted early run keeps having its messages renamed after the question arrived (seconds).
ADOPTED_SECONDS = 60.0
#: Most bus messages one early run may hold before it is dropped.
MAX_HELD = 64
#: Most dropped ids and most remembered contexts.
MAX_TOMBSTONES = 256
MAX_CONTEXTS = 1024
#: Threads that run probes and early injections.
EARLY_WORKERS = 2

#: The ask's per-turn ids: not part of what makes two questions the same.
_VOLATILE_CONTEXT_KEYS = ("request_id", "thalovant_request_id")
#: Keys the hub itself writes while injecting; never part of a satellite's own context.
_HUB_CONTEXT_KEYS = ("peer", "source", "destination", "utterance_id")

PROBING, RUNNING, ADOPTED, DEAD = "probing", "running", "adopted", "dead"

_local = threading.local()


def normalize_text(text: str) -> str:
    """The words in a form two spellings of the same sentence share.

    Args:
        text: The words as transcribed or as the satellite asked them.

    Returns:
        NFKC, case folded, punctuation and spaces at the edges dropped, inner whitespace collapsed.
    """
    folded = unicodedata.normalize("NFKC", text or "").casefold()
    folded = re.sub(r"\s+", " ", folded)
    return folded.strip(" \t\r\n,.;:!?¿¡\"'«»“”")


def text_hash(text: str) -> str:
    """The hash an early run and the satellite's question are matched by.

    Args:
        text: The words.

    Returns:
        A SHA-256 hex digest of the normalized words.
    """
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def strip_wake_word(text: str, wake_words: List[str]) -> str:
    """Drop a leading wake word, as the satellite does before it asks.

    The satellite strips its own wake word from the words it asks about. The hub is told which words to treat
    that way (``early_skill_wake_words``); when none is configured, nothing is stripped and a question that
    starts with the wake word never matches its early run, which only loses the saving.

    Args:
        text: The transcription.
        wake_words: Wake words, any case or accent, e.g. ``["thalovant"]``.

    Returns:
        The words after a leading wake word and the punctuation behind it, or ``text`` unchanged.
    """
    folded = normalize_text(text)
    for word in wake_words:
        w = normalize_text(word)
        if w and (folded == w or folded.startswith(w + " ") or folded.startswith(w + ",")):
            # drop as many characters as the wake word has words, from the original spelling
            count = len(w.split())
            parts = re.split(r"(\s+)", text.strip(), maxsplit=2 * count)
            rest = "".join(parts[2 * count:]) if len(parts) > 2 * count else ""
            return rest.lstrip(" \t,.;:!?")
    return text


def _without_volatile(context: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of a question's context without what changes on every turn or what the hub writes."""
    out = copy.deepcopy(context)
    for key in _VOLATILE_CONTEXT_KEYS + _HUB_CONTEXT_KEYS:
        out.pop(key, None)
    session = out.get("session")
    if isinstance(session, dict):
        session.pop("request_id", None)
    return out


def fingerprint(text: str, lang: Optional[str], context: Dict[str, Any]) -> str:
    """What two questions must share for one's answer to stand for the other's.

    Args:
        text: The words.
        lang: The question's language tag.
        context: The question's message context.

    Returns:
        A SHA-256 hex digest over the normalized words, the language and the context (request ids and the
        hub's own stamps left out). A different place, region, unit, session or language is a different
        fingerprint.
    """
    blob = json.dumps({"text": normalize_text(text), "lang": lang, "context": _without_volatile(context)},
                      sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass
class EarlyRun:
    """One question started early for one connection."""
    id: str
    peer: str
    client: Any
    text_hash: str
    fingerprint: str
    created: float = field(default_factory=time.monotonic)
    state: str = PROBING
    held: List[HiveMessage] = field(default_factory=list)
    denied: bool = False
    ask_ids: Dict[str, str] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)
    timer: Optional[threading.Timer] = None


_send_original = HiveMindClientConnection.send
_send_lock = threading.Lock()
_send_engines: List["EarlyTurns"] = []
_send_patched = False


def _tapped_send(self: HiveMindClientConnection, message: HiveMessage, plaintext: Optional[str] = None):
    """``HiveMindClientConnection.send`` with the early runs' hold in front of it."""
    for engine in tuple(_send_engines):
        try:
            consumed = engine.intercept(self, message)
        except Exception as e:  # the hold must never lose a message it does not understand
            LOG.warning(f"early_skill: {type(e).__name__} in the send hold, sending as is")
            consumed = False
        if consumed:
            return None
    return _send_original(self, message, plaintext)


def _install_send_hold(engine: "EarlyTurns") -> None:
    """Put ``engine`` in front of every connection's ``send`` (once per process)."""
    global _send_patched
    with _send_lock:
        if not _send_patched:
            HiveMindClientConnection.send = _tapped_send
            _send_patched = True
        _send_engines.append(engine)


def _remove_send_hold(engine: "EarlyTurns") -> None:
    """Take ``engine`` out; the last one out restores ``send``."""
    global _send_patched
    with _send_lock:
        if engine in _send_engines:
            _send_engines.remove(engine)
        if not _send_engines and _send_patched:
            HiveMindClientConnection.send = _send_original
            _send_patched = False


class EarlyTurns:
    """Starts allow-listed intents when the words exist, and holds their replies until the question comes.

    Args:
        hm_protocol_getter: Returns the hub's HiveMind protocol (set after this object is built).
        allow: ``fnmatch`` patterns on an intent's ``skill_id`` or ``skill_id:intent``; only these start early.
        ttl_seconds: How long an early run waits for the satellite's question.
        probe_seconds: How long the intent probe may take.
        wake_words: Wake words the satellite strips from the words it asks about.
        max_held: Most bus messages one early run may hold.
        workers: Threads for probes and early injections.
    """

    def __init__(self, hm_protocol_getter: Callable[[], Any], allow: List[str],
                 ttl_seconds: float = DEFAULT_TTL_SECONDS, probe_seconds: float = DEFAULT_PROBE_SECONDS,
                 wake_words: Optional[List[str]] = None, max_held: int = MAX_HELD,
                 workers: int = EARLY_WORKERS) -> None:
        self._hm_getter = hm_protocol_getter
        self.allow = [p for p in (allow or []) if p]
        self.ttl = float(ttl_seconds)
        self.probe_seconds = float(probe_seconds)
        self.wake_words = list(wake_words or [])
        self.max_held = int(max_held)
        self._lock = threading.RLock()
        self._by_peer: Dict[str, EarlyRun] = {}
        self._by_id: Dict[str, EarlyRun] = {}
        self._dead: Dict[str, float] = {}
        self._contexts: Dict[str, Tuple[Dict[str, Any], Optional[str]]] = {}
        self._pool = ThreadPoolExecutor(max_workers=max(1, int(workers)), thread_name_prefix="early-skill")
        self._orig_inject: Optional[Callable[..., Any]] = None
        self._wrapped_hm: Any = None
        self.stats: Dict[str, int] = {
            "started": 0, "no_context": 0, "not_allowed": 0, "no_match": 0, "probe_failed": 0,
            "adopted": 0, "mismatch": 0, "expired": 0, "denied": 0, "superseded": 0, "overflow": 0,
            "ask_first": 0, "dropped_messages": 0}
        _install_send_hold(self)

    # ------------------------------------------------------------------ install

    def ensure_installed(self) -> bool:
        """Put the adoption check in front of the hub's injection of satellite questions.

        Done on first use, not at construction: the HiveMind protocol is attached to the binary protocol
        after it is built.

        Returns:
            True when the check is in place.
        """
        hm = self._hm_getter()
        if hm is None:
            return False
        with self._lock:
            if self._wrapped_hm is hm:
                return True
            if self._wrapped_hm is not None:
                self._restore()
            self._orig_inject = hm.handle_inject_agent_msg
            hm.handle_inject_agent_msg = self._inject_wrapper
            self._wrapped_hm = hm
        return True

    def _restore(self) -> None:
        """Put the hub's own injection back."""
        hm = self._wrapped_hm
        if hm is not None:
            try:
                del hm.handle_inject_agent_msg  # the instance attribute: the class's method shows again
            except AttributeError:
                if self._orig_inject is not None:
                    hm.handle_inject_agent_msg = self._orig_inject
        self._wrapped_hm = None
        self._orig_inject = None

    def shutdown(self) -> None:
        """Stop: drop every early run, put ``send`` and the injection back."""
        with self._lock:
            runs = list(self._by_id.values())
        for run in runs:
            self._kill(run, "shutdown")
        self._restore()
        _remove_send_hold(self)
        self._pool.shutdown(wait=False)

    def _inject_wrapper(self, message: Message, client: HiveMindClientConnection) -> None:
        """The hub's ``handle_inject_agent_msg``, with the question matched to an early run first."""
        try:
            if message.msg_type == UTTERANCE_MSG_TYPE:
                if self.adopt(client, message):
                    return
        except Exception as e:  # never lose the question
            LOG.warning(f"early_skill: {type(e).__name__} matching a question, asking as usual")
        self.note_ask(client, message)
        self._orig_inject(message, client)

    # ------------------------------------------------------------------ state

    def _forget_context(self, peer: str) -> None:
        with self._lock:
            self._contexts.pop(peer, None)

    def drop(self, peer: str) -> None:
        """A connection closed: forget its context and drop its early run."""
        self._forget_context(peer)
        with self._lock:
            run = self._by_peer.get(peer)
        if run is not None:
            self._kill(run, "disconnect")

    def note_ask(self, client: HiveMindClientConnection, message: Message) -> None:
        """Remember a satellite's own question context: the next early run on this connection copies it.

        Args:
            client: The asking connection.
            message: Its ``recognizer_loop:utterance``, before the hub rewrites its session.
        """
        if message.msg_type != UTTERANCE_MSG_TYPE or not isinstance(message.context, dict):
            return
        ctx = copy.deepcopy(message.context)
        lang = message.data.get("lang") if isinstance(message.data, dict) else None
        with self._lock:
            self._contexts.pop(client.peer, None)
            if len(self._contexts) >= MAX_CONTEXTS:
                self._contexts.pop(next(iter(self._contexts)))
            self._contexts[client.peer] = (ctx, lang if isinstance(lang, str) else None)

    def _purge_dead(self, now: float) -> None:
        for rid in [r for r, until in self._dead.items() if until <= now]:
            self._dead.pop(rid, None)

    def _bury(self, run: EarlyRun) -> None:
        with self._lock:
            now = time.monotonic()
            self._purge_dead(now)
            if len(self._dead) >= MAX_TOMBSTONES:
                self._dead.pop(next(iter(self._dead)))
            self._dead[run.id] = now + TOMBSTONE_SECONDS
            self._by_id.pop(run.id, None)
            if self._by_peer.get(run.peer) is run:
                self._by_peer.pop(run.peer, None)

    def _kill(self, run: EarlyRun, reason: str, stat: Optional[str] = None) -> None:
        """Drop an early run: what it held is thrown away and what it still sends is swallowed."""
        with run.lock:
            if run.state == DEAD:
                return
            run.state = DEAD
            self.stats["dropped_messages"] += len(run.held)
            run.held.clear()
            if run.timer is not None:
                run.timer.cancel()
        self._bury(run)
        if stat:
            self.stats[stat] += 1
        LOG.info(f"early_skill: run {run.id} dropped ({reason})")

    # ------------------------------------------------------------------ start

    def _candidate_text(self, transcription: str) -> str:
        return strip_wake_word(transcription, self.wake_words).strip()

    def start(self, client: HiveMindClientConnection, transcription: str) -> Optional[EarlyRun]:
        """The words came back for ``client``: maybe start the answer.

        Called after the words were sent to the satellite. Never blocks the caller: the probe and the
        injection run on this object's own threads.

        Args:
            client: The asking connection.
            transcription: The best transcription, as the satellite will read it.

        Returns:
            The early run, or ``None`` when nothing is started (no allow list, no context to copy, no words).
        """
        if not self.allow or not isinstance(transcription, str) or not transcription.strip():
            return None
        if not self.ensure_installed():
            return None
        text = self._candidate_text(transcription)
        if not text:
            return None
        with self._lock:
            known = self._contexts.get(client.peer)
            if known is None:
                self.stats["no_context"] += 1
                return None
            ctx, lang = known
            ctx = copy.deepcopy(ctx)
            old = self._by_peer.get(client.peer)
        if old is not None:
            self._kill(old, "a newer question", "superseded")
        run = EarlyRun(id=EARLY_ID_PREFIX + uuid.uuid4().hex[:16], peer=client.peer, client=client,
                       text_hash=text_hash(text), fingerprint=fingerprint(text, lang, ctx))
        with self._lock:
            self._by_peer[client.peer] = run
            self._by_id[run.id] = run
            self.stats["started"] += 1
        run.timer = threading.Timer(self.ttl, self._expire, (run,))
        run.timer.daemon = True
        run.timer.start()
        try:
            self._pool.submit(self._run, run, client, text, lang, ctx)
        except RuntimeError:
            self._kill(run, "no thread")
            return None
        return run

    def _expire(self, run: EarlyRun) -> None:
        """No question came in time."""
        with run.lock:
            adopted = run.state in (ADOPTED, DEAD)
        if not adopted:
            self._kill(run, "no question within the wait", "expired")

    def _early_message(self, run: EarlyRun, text: str, lang: Optional[str], ctx: Dict[str, Any]) -> Message:
        """The question as the satellite will send it, under this run's own request ids."""
        ctx = copy.deepcopy(ctx)
        ctx["request_id"] = run.id
        ctx["thalovant_request_id"] = run.id
        session = ctx.get("session")
        if isinstance(session, dict) and "request_id" in session:
            session["request_id"] = run.id
        data = {"utterances": [text]}
        if lang:
            data["lang"] = lang
        return Message(UTTERANCE_MSG_TYPE, data, ctx)

    def _probe(self, run: EarlyRun, client: HiveMindClientConnection, hm: Any, text: str,
               lang: Optional[str], ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Ask the intent service which intent matches, without running it.

        Returns:
            The intent's data (``intent_name``, ``skill_id``, ...), or ``None`` for no match.

        Raises:
            TimeoutError: The intent service did not answer in ``probe_seconds``.
        """
        probe = Message(PROBE_MSG_TYPE, {"utterance": text, "lang": lang or "en-US"}, copy.deepcopy(ctx))
        probe = hm._install_client_session(probe, client)  # the session id the real question will have
        # not addressed to the satellite: the probe's answer must not be forwarded to it
        probe.context["source"] = "thalovant.early"
        probe.context["destination"] = ["thalovant.early"]
        probe.context["thalovant_early_probe"] = run.id
        probe.context["request_id"] = run.id
        done = threading.Event()
        answer: Dict[str, Any] = {}

        def on_reply(msg: Message) -> None:
            if msg.context.get("thalovant_early_probe") == run.id:
                answer["intent"] = msg.data.get("intent")
                done.set()

        bus = hm.get_bus(client)
        bus.on(PROBE_REPLY_TYPE, on_reply)
        try:
            bus.emit(probe)
            if not done.wait(self.probe_seconds):
                raise TimeoutError("the intent probe did not answer")
        finally:
            bus.remove(PROBE_REPLY_TYPE, on_reply)
        intent = answer.get("intent")
        return intent if isinstance(intent, dict) else None

    def is_allowed(self, intent: Dict[str, Any]) -> bool:
        """Whether a probed intent is on the allow list.

        Args:
            intent: The probe's intent data.

        Returns:
            True when ``skill_id`` or ``intent_name`` matches a pattern of ``early_skill_allow``.
        """
        names = [str(intent.get("intent_name") or ""), str(intent.get("skill_id") or "")]
        return any(name and fnmatch.fnmatchcase(name, pattern) for name in names for pattern in self.allow)

    def _run(self, run: EarlyRun, client: HiveMindClientConnection, text: str, lang: Optional[str],
             ctx: Dict[str, Any]) -> None:
        """Probe, then (if the intent is allowed and the question has not come) inject the question."""
        try:
            hm = self._hm_getter()
            try:
                intent = self._probe(run, client, hm, text, lang, ctx)
            except Exception as e:
                self._kill(run, f"the probe failed ({type(e).__name__})", "probe_failed")
                return
            if intent is None:
                self._kill(run, "no intent matches", "no_match")
                return
            if not self.is_allowed(intent):
                self._kill(run, "the intent is not on the allow list", "not_allowed")
                return
            with run.lock:
                if run.state != PROBING:
                    return  # the question came first, or the run was dropped
                run.state = RUNNING
            message = self._early_message(run, text, lang, ctx)
            _local.peer = client.peer
            try:
                self._orig_inject(message, client)
            finally:
                _local.peer = None
            if run.denied:
                self._kill(run, "the hub's policy refused it", "denied")
        except Exception as e:
            LOG.warning(f"early_skill: {type(e).__name__} starting run {run.id}")
            self._kill(run, "error")

    # ------------------------------------------------------------------ adopt

    def adopt(self, client: HiveMindClientConnection, message: Message) -> bool:
        """The satellite's own question came: take the early run's answer if it is the same question.

        Args:
            client: The asking connection.
            message: Its ``recognizer_loop:utterance``, as received.

        Returns:
            True when the early run answers it: the caller must not inject the question again. False: ask as
            usual (the early run, if any, was dropped).
        """
        with self._lock:
            run = self._by_peer.get(client.peer)
        if run is None:
            self.stats["ask_first"] += 1
            return False
        words = (message.data.get("utterances") or [""])[0] if isinstance(message.data, dict) else ""
        lang = message.data.get("lang") if isinstance(message.data, dict) else None
        same = (isinstance(words, str) and text_hash(words) == run.text_hash
                and fingerprint(words, lang if isinstance(lang, str) else None, message.context) == run.fingerprint)
        with run.lock:
            state = run.state
            if state != RUNNING or run.denied or not same:
                pass
            else:
                run.ask_ids = {k: message.context[k] for k in _VOLATILE_CONTEXT_KEYS
                               if isinstance(message.context.get(k), str)}
                session = message.context.get("session")
                if isinstance(session, dict) and isinstance(session.get("request_id"), str):
                    run.ask_ids["session.request_id"] = session["request_id"]
                run.state = ADOPTED
                if run.timer is not None:
                    run.timer.cancel()
                held, run.held = run.held, []
                for hmessage in held:
                    _send_original(run.client, self._restamped(run, hmessage))
                with self._lock:
                    self._by_peer.pop(client.peer, None)
                self.stats["adopted"] += 1
                forget = threading.Timer(ADOPTED_SECONDS, self._forget_adopted, (run,))
                forget.daemon = True
                forget.start()
                LOG.info(f"early_skill: run {run.id} answers the question, {len(held)} held messages sent")
                return True
        if state == PROBING:
            self._kill(run, "the question came before the intent was known", "ask_first")
        else:
            self._kill(run, "the question differs" if not same else "not runnable", "mismatch")
        return False

    def _forget_adopted(self, run: EarlyRun) -> None:
        with self._lock:
            self._by_id.pop(run.id, None)

    def _restamped(self, run: EarlyRun, hmessage: HiveMessage) -> HiveMessage:
        """A copy of an early message that carries the satellite's own request ids."""
        out = copy.deepcopy(hmessage)
        payload = out.payload
        context = payload.context if isinstance(payload, Message) else (payload.get("context") or {})
        for key in _VOLATILE_CONTEXT_KEYS:
            if key in run.ask_ids:
                context[key] = run.ask_ids[key]
        session = context.get("session")
        if isinstance(session, dict) and "session.request_id" in run.ask_ids:
            session["request_id"] = run.ask_ids["session.request_id"]
        return out

    # ------------------------------------------------------------------ hold

    def intercept(self, client: HiveMindClientConnection, hmessage: HiveMessage) -> bool:
        """Called in front of every ``client.send``.

        Returns:
            True when the message was taken: held for an early run, dropped (a dropped run's, or the hub's
            refusal of an early injection), or sent here with the satellite's request ids.
        """
        if not self._by_id and not self._dead and getattr(_local, "peer", None) is None:
            return False
        if hmessage.msg_type != HiveMessageType.BUS:
            return False
        payload = hmessage.payload
        if isinstance(payload, Message):
            msg_type, context = payload.msg_type, payload.context
        elif isinstance(payload, dict):
            msg_type, context = payload.get("type"), payload.get("context") or {}
        else:
            return False
        if getattr(_local, "peer", None) == client.peer and msg_type == "hive.policy.denied":
            with self._lock:
                run = self._by_peer.get(client.peer)
            if run is not None:
                run.denied = True
            return True  # the satellite never asked: the refusal is for its real question, if it comes
        rid = context.get("request_id") if isinstance(context, dict) else None
        if not isinstance(rid, str) or not rid.startswith(EARLY_ID_PREFIX):
            return False
        with self._lock:
            run = self._by_id.get(rid)
            buried = rid in self._dead
        if run is None:
            if buried:
                self.stats["dropped_messages"] += 1
            return buried
        overflow = False
        with run.lock:
            if run.state in (PROBING, RUNNING):
                if len(run.held) >= self.max_held:
                    overflow = True
                else:
                    run.held.append(hmessage)
                    return True
            elif run.state == ADOPTED:
                _send_original(client, self._restamped(run, hmessage))
                if msg_type == HANDLED_MSG_TYPE:
                    self._forget_adopted(run)
                return True
            else:
                self.stats["dropped_messages"] += 1
                return True
        if overflow:
            self._kill(run, "too many held messages", "overflow")
        return True
