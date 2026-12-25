# Operations
<!-- agent-hint
covers: client permissions, satellites, audio format limits, load on the server, log messages
source: hivemind_audio_binary_protocol/protocol.py, hivemind_audio_binary_protocol/agent_requests.py, hivemind_audio_binary_protocol/tts_handler.py
generated: no
verify: python3 docs/check_examples.py
see: audio_flow.md
-->

This page helps you to run the plugin: which permissions a client needs, what the server loads, and what the log says.

## Client permissions

A client that you add with no `--allow` has an empty list of allowed message types. hivemind-core denies all messages and
all audio of such a client. Grant the types that the client sends:

| What the client sends | Grant |
| :--- | :--- |
| `RAW_AUDIO` | `recognizer_loop:utterance` |
| `STT_AUDIO_HANDLE` | `recognizer_loop:utterance` |
| `STT_AUDIO_TRANSCRIBE` | one message type or more, of any name |
| `recognizer_loop:b64_audio` | `recognizer_loop:b64_audio` |
| `recognizer_loop:b64_transcribe` | `recognizer_loop:b64_transcribe` |
| `speak:synth` | `speak:synth` |
| `speak:b64_audio` | `speak:b64_audio` |
| `ovos.utterance.speak.b64` | `ovos.utterance.speak.b64` |

hivemind-core has no separate permission for binary audio. A client with one allowed type or more can send it.

Use `--allow` when you add the client, or grant the types later with the node ID of the client:

```bash
hivemind-core allow-msg "recognizer_loop:utterance" "speak:synth" <node_id>
```

## Satellites

[hivemind-mic-satellite](https://github.com/JarbasHiveMind/hivemind-mic-satellite) streams its microphone as
`RAW_AUDIO`. The
[HiveMind community docs](https://jarbashivemind.github.io/HiveMind-community-docs/server/audio-binary-protocol/) say
which other satellites use this plugin.

## Audio format

Send headerless PCM: 16000 Hz, 2 bytes for each sample, one channel. A request states the rate and the width, and it
has no field for the number of channels. The plugin does not convert audio:

- It refuses another sample rate or width
  ([issue 83](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/issues/83)).
- It reads the header of a WAV file as samples and ignores the format that the header states. A WAV file at a rate
  other than 16000 Hz, or with two channels, gives a wrong or empty transcription
  ([issue 85](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/issues/85)).

Set the microphone of the satellite to the correct format.

## Load on the server

- The plugin loads one STT, one TTS and one VAD plugin at startup. All clients share them.
- Each client that streams its microphone gets its own listener thread and its own wake word engine. They load when the
  first chunk arrives.
- The thread of the binary STT requests, one message request thread and each listener thread can call the STT plugin
  at the same time.
- The TTS engine runs one synthesis at a time. An engine that does not return stops the speech of all clients, except
  for sentences in the TTS cache.

## Log messages

| Log text | Meaning |
| :--- | :--- |
| `No config passed to AudioBinaryProtocol` | The plugin block is absent or empty. The plugin reads `mycroft.conf`. |
| `has no entry in` | The wake word has no definition in `hotwords`. The plugin does not start. |
| `Rejecting audio from` | A binary payload has an unsupported format. |
| `Rejecting b64 audio` | A Base64 request has an unsupported format. |
| `that wait are too large` | A client has more than 16 MiB of requests that wait. |
| `left before its answer was ready` | The client disconnected. The plugin drops the answer. |
| `its access key was revoked` | The plugin drops the speech of that client. |
| `unknown source client` | A `recognizer_loop:b64_transcribe` message on the agent bus names no connected client. |

## Write a binary protocol plugin

The base class is `BinaryDataHandlerProtocol` of
[hivemind-plugin-manager](https://github.com/JarbasHiveMind/hivemind-plugin-manager). The community docs page
[Writing plugins](https://jarbashivemind.github.io/HiveMind-community-docs/developers/writing-plugins/) gives the
contract.

---

[← Prev](audio_flow.md) · [Home](index.md)
