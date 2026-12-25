#!/usr/bin/env python3
"""Compare the tables and code blocks of README.md and docs/ with the source.

Standard library only. The source files are read as text and as an AST, never
imported. Prints what it compared and exits 1 on a difference.
"""
import ast
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "hivemind_audio_binary_protocol"
SOURCES = {name: (PKG / name).read_text() for name in
           ("protocol.py", "agent_requests.py", "asr_handler.py", "tts_handler.py")}
TREES = {name: ast.parse(text) for name, text in SOURCES.items()}
README = (ROOT / "README.md").read_text()
PAGES = {p.name: p.read_text() for p in (ROOT / "docs").glob("*.md")}

#: Values of ovos_spec_tools.messages.SpecMessage, which is not part of this repository.
SPEC = {"SPEAK_B64": "ovos.utterance.speak.b64",
        "AUDIO_SPEECH": "ovos.audio.speech",
        "MIC_LISTEN": "ovos.mic.listen"}

CHAINS = {"audio_transformers": "transform_audio",
          "utterance_transformers": "transform_utterances",
          "metadata_transformers": "metadata_transformers.transform",
          "dialog_transformers": "transform_dialogs",
          "tts_transformers": "transform_tts_audio"}

#: The methods that serve each request. RAW_AUDIO is served by the listener callbacks.
ENTRIES = {"RAW_AUDIO": ("add_listener", "text_callback"),
           "STT_AUDIO_TRANSCRIBE": ("_transcribe_and_reply",),
           "STT_AUDIO_HANDLE": ("_transcribe_and_handle",),
           "recognizer_loop:b64_audio": ("handle_audio_b64",),
           "recognizer_loop:b64_transcribe": ("handle_transcribe_b64",),
           "speak:synth": ("handle_speak_synth",),
           "speak:b64_audio": ("handle_speak_b64",),
           "ovos.utterance.speak.b64": ("handle_speak_b64",)}

errors = []


def check(what, documented, source):
    print(f"{what}: {len(source)} in the source, {len(documented)} in the page")
    if documented != source:
        errors.append(f"{what}\n  page:   {documented}\n  source: {source}")


def table(text, first_header):
    """The rows of the table whose first header cell is ``first_header``."""
    rows, inside = [], False
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.startswith("|") and cells[0] == first_header:
            inside, rows = True, [cells]
        elif inside and line.startswith("|"):
            rows.append(cells)
        elif inside:
            break
    return [rows[0]] + rows[2:]


def names(cell):
    return re.findall(r"`([^`]+)`", cell)


# entry point and server.json blocks
entry_points = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]
plugin, = entry_points["hivemind.binary.protocol"]
blocks = [json.loads(b) for text in (README, *PAGES.values())
          for b in re.findall(r"```json\n(.*?)```", text, re.S)]
for block in blocks:
    binary = block["binary_protocol"]
    check("server.json module", [binary["module"]], [plugin])
    check("server.json block keys", sorted(set(binary) - {"module"}), [plugin])
    check("server.json required keys", sorted(binary[plugin]), ["stt", "tts", "vad"])

# config keys and literal defaults
keys, defaults = set(), {}
for node in ast.walk(TREES["protocol.py"]):
    if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "self.config" \
            and isinstance(node.slice, ast.Constant):
        keys.add(node.slice.value)
    if isinstance(node, ast.Call) and ast.unparse(node.func) == "self.config.get":
        keys.add(node.args[0].value)
        if len(node.args) == 2:
            defaults[node.args[0].value] = json.dumps(ast.literal_eval(node.args[1]))
for where, text in (("README.md", README), ("configuration.md", PAGES["configuration.md"])):
    rows = table(text, "Key")[1:]
    check(f"{where} config keys", sorted(k for r in rows for k in names(r[0])), sorted(keys))
    documented = {names(r[0])[0]: names(r[1])[0] for r in rows if names(r[0])[0] in defaults}
    check(f"{where} config defaults", documented, {k: defaults[k] for k in documented or defaults})
    check(f"{where} keys with a default", sorted(documented), sorted(defaults))

# transformer chains for each request, by the calls reachable from its handler
calls = {}
for tree in TREES.values():
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            found = calls.setdefault(node.name, set())
            for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
                func = ast.unparse(call.func)
                found.add(func.split(".")[-1])
                if func.endswith("metadata_transformers.transform"):
                    found.add("metadata_transformers.transform")


def reachable(start):
    seen, todo = set(), list(start)
    while todo:
        for name in calls.get(todo.pop(), ()):
            if name not in seen:
                seen.add(name)
                todo.append(name)
    return seen


header, *rows = table(PAGES["configuration.md"], "Request")
documented = {request: {names(h)[0]: cell for h, cell in zip(header[1:], r[1:])}
              for r in rows for request in names(r[0])}
source = {request: {chain: "yes" if call in reachable(entry) else "no" for chain, call in CHAINS.items()}
          for request, entry in ENTRIES.items()}
check("transformer chains", documented, source)

# binary handlers
documented = {names(r[0])[0]: names(r[1])[0] for r in table(PAGES["audio_flow.md"], "Binary payload type")[1:]}
check("binary handlers", documented,
      {"RAW_AUDIO": "handle_microphone_input", "STT_AUDIO_TRANSCRIBE": "handle_stt_transcribe_request",
       "STT_AUDIO_HANDLE": "handle_stt_handle_request"})
check("binary handlers exist", sorted(documented.values()), sorted(set(documented.values()) & set(calls)))

# message requests that the plugin takes
topics = []
for node in ast.walk(TREES["agent_requests.py"]):
    if isinstance(node, ast.AnnAssign) and ast.unparse(node.target) == "self._handlers":
        topics = [k.value if isinstance(k, ast.Constant) else SPEC[ast.unparse(k).split(".")[1]]
                  for k in node.value.keys]
check("message requests", sorted(names(r[0])[0] for r in table(PAGES["audio_flow.md"], "Message")[1:]),
      sorted(topics))
grants = {names(r[0])[0]: names(r[1]) for r in table(PAGES["operations.md"], "What the client sends")[1:]}
check("permissions of the message requests", {t: grants.get(t) for t in topics}, {t: [t] for t in topics})

# mycroft.conf fallback
fallback = {node.targets[0].slice.value: ".".join(re.findall(r"\['(\w+)'\]", ast.unparse(node.value)))
            for node in ast.walk(TREES["protocol.py"]) if isinstance(node, ast.Assign)
            and ast.unparse(node.targets[0]).startswith("self.config[") and ast.unparse(node.value).startswith("config[")}
fallback["wake_word"] = fallback.pop("wakeword")
check("mycroft.conf fallback",
      {names(r[0])[0]: names(r[1])[0] for r in table(PAGES["configuration.md"], "Plugin key")[1:]}, fallback)

# message types of the answer tables: each one is named by the code that serves its request
named = {}
for tree in TREES.values():
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            found = named.setdefault(node.name, set())
            for n in ast.walk(node):
                if isinstance(n, ast.Constant) and isinstance(n.value, str):
                    found.add(n.value)
                elif isinstance(n, ast.Attribute) and ast.unparse(n.value) == "SpecMessage":
                    found.add(SPEC[n.attr])
#: The methods that answer a failure from outside the calls of ENTRIES.
FAILURES = {"RAW_AUDIO": ("error_callback",),
            "STT_AUDIO_TRANSCRIBE": ("handle_transcribe_request",),
            "STT_AUDIO_HANDLE": ("handle_handle_request",)}
for heading in ("Answers", "Failure answers"):
    section = PAGES["audio_flow.md"].split(f"\n## {heading}\n")[1].split("\n## ")[0]
    rows = table(section, "Request")[1:]
    check(f"{heading}: requests", sorted(n for r in rows for n in names(r[0])), sorted(ENTRIES))
    for row in rows:
        types = sorted({t for cell in row[1:] for t in names(cell)
                        if re.fullmatch(r"[a-z0-9_.:]+", t) and (":" in t or t.startswith("ovos."))})
        for request in names(row[0]):
            start = ENTRIES.get(request, ()) + FAILURES.get(request, ())
            source = set().union(*(named.get(f, set()) for f in set(start) | reachable(start)))
            check(f"{heading}: message types of {request}", types, [t for t in types if t in source])

# error codes
codes = {code for text in SOURCES.values() for code in re.findall(r'"error": "([a-z_]+)"', text)}
check("error codes", sorted(set(re.findall(r'"error": "([a-z_]+)"', PAGES["audio_flow.md"]))), sorted(codes))


# numbers
def constant(module, name):
    for node in TREES[module].body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == name:
            return eval(compile(ast.Expression(node.value), module, "eval"), {"__builtins__": {}})


chunks = int(re.search(r"Queue\(maxsize=(\d+)\)", SOURCES["protocol.py"]).group(1))
for phrase in (f"accepts {constant('protocol.py', 'SAMPLE_RATE')} Hz with a sample width of "
               f"{constant('protocol.py', 'SAMPLE_WIDTH')} bytes",
               f"default to {constant('protocol.py', 'SAMPLE_RATE')} and {constant('protocol.py', 'SAMPLE_WIDTH')}.",
               f"queue of {chunks} chunks",
               f"When {constant('asr_handler.py', 'STT_MAX_PENDING')} requests wait",
               f"can use {constant('agent_requests.py', 'MAX_WAITING_BYTES') // 2 ** 20} MiB"):
    check(f"number '{phrase}'", [phrase in " ".join(PAGES["audio_flow.md"].split())], [True])

# log messages, joined across the string pieces of the source
logged = " ".join(node.value for tree in TREES.values() for node in ast.walk(tree)
                  if isinstance(node, ast.Constant) and isinstance(node.value, str))
quoted = [names(r[0])[0] for r in table(PAGES["operations.md"], "Log text")[1:]]
check("log messages", quoted, [q for q in quoted if q in logged])

if errors:
    print("\nDIFFERENCES:\n" + "\n".join(errors))
    sys.exit(1)
print("no difference")
