# AGENTS.md: hivemind-audio-binary-protocol

Binary protocol plugin for hivemind-core: wake word, VAD, STT and TTS on the server for HiveMind satellites. The entry
point is `hivemind-audio-binary-protocol-plugin` in the group `hivemind.binary.protocol`.

## Map

| Path | Holds |
| :--- | :--- |
| `hivemind_audio_binary_protocol/protocol.py` | `AudioBinaryProtocol` (entry point), the configuration, the handlers, the microphone listeners |
| `hivemind_audio_binary_protocol/agent_requests.py` | The audio requests in ordinary messages, their threads and queues |
| `hivemind_audio_binary_protocol/asr_handler.py` | The thread of the binary STT requests |
| `hivemind_audio_binary_protocol/tts_handler.py` | TTS, TTS prefetch, one synthesis at a time |
| `hivemind_audio_binary_protocol/transformers.py` | The plugin selection of the transformer chains |
| `tests/` | Unit tests |
| `tests/e2e/` | An in-process HiveMind topology with `hivescope` and stub plugins |
| `docs/` | User documentation. `docs/check_examples.py` compares its tables with the code |

## Setup, test and lint

```bash
uv venv
uv pip install --python .venv/bin/python --prerelease=allow -e ".[test]"
.venv/bin/pytest tests -v          # .github/workflows/build_tests.yml and coverage.yml
ruff check .                       # .github/workflows/lint.yml
python3 docs/check_examples.py     # the documentation tables
```

`hivemind-core` is not a runtime dependency: the server that loads the plugin supplies it. The `test` extra installs it.

CI also runs `opm-check.yml` (the plugin must be discoverable), `license_check.yml`, `pip_audit.yml`,
`repo-health.yml` and `release-preview.yml`.

## Rules that the tests enforce

- A request with an unsupported audio format gets an error answer. It is not transcribed
  (`tests/test_audio_format.py`).
- A wake word with no `hotwords` entry fails at construction (`tests/test_config_validation.py`).
- The microphone queue has a limit and drops the oldest chunk (`tests/test_hardening.py`).
- Binary STT does not run on the connection thread (`tests/test_stt_off_transport.py`).
- The TTS engine runs one synthesis at a time (`tests/test_tts_prefetch_small.py`).
- Each request gets an answer, also when the engine fails (`tests/e2e/test_failure_answers.py`).
- An audio request gets one answer when an OpenVoiceOS service is on the same bus
  (`tests/e2e/test_one_component_answers.py`).

## Compatibility

- Satellites and servers run different versions. Keep the meaning of the payload types, the config keys and the answers.
- Reuse the `recognizer_loop:*` and `speak:*` topics and the names in `ovos_spec_tools.messages.SpecMessage`. Do not add
  a topic of the plugin's own.

## Releases

A merge to `dev` publishes an alpha (`release_workflow.yml`). Do not edit `version.py`. Floor pins only, no lockfiles.
