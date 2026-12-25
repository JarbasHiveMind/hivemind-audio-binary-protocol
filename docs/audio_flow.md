# Audio flow
<!-- agent-hint
covers: each audio request, its answer and failure answer, the microphone stream, threads, order and STT language
source: hivemind_audio_binary_protocol/protocol.py, hivemind_audio_binary_protocol/asr_handler.py, hivemind_audio_binary_protocol/agent_requests.py, hivemind_audio_binary_protocol/tts_handler.py
generated: no
verify: python3 docs/check_examples.py
see: operations.md
-->

This page says what a client can send, what it gets back, and which thread does the work.

## Requests

A client sends audio in binary payloads or in ordinary bus messages.

| Binary payload type | Handler | Use |
| :--- | :--- | :--- |
| `RAW_AUDIO` | `handle_microphone_input` | A continuous microphone stream. The server detects the wake word. |
| `STT_AUDIO_TRANSCRIBE` | `handle_stt_transcribe_request` | One recording. The client gets the text. |
| `STT_AUDIO_HANDLE` | `handle_stt_handle_request` | One recording. The agent gets the utterance. |

The metadata of a payload gives `sample_rate`, `sample_width` and `lang`. The first two default to 16000 and 2.

| Message | Data | Use |
| :--- | :--- | :--- |
| `recognizer_loop:b64_audio` | `audio`, `sample_rate`, `sample_width`, `lang` | The agent gets the utterance. |
| `recognizer_loop:b64_transcribe` | `audio`, `sample_rate`, `sample_width`, `lang` | The client gets the text. |
| `speak:synth` | `utterance`, `lang` | The client gets the speech in a binary payload. |
| `speak:b64_audio` | `utterance`, `lang` | The client gets the speech in Base64. |
| `ovos.utterance.speak.b64` | `utterance`, `lang`, `listen` | The specification name of `speak:b64_audio`. |

`audio` is Base64 PCM. `audio`, or `utterance` for a speech request, is necessary. The other fields are optional.

## Answers

| Request | Answer |
| :--- | :--- |
| `RAW_AUDIO` | The listener events. `recognizer_loop:utterance` also goes to the agent. See [Microphone stream](#microphone-stream). |
| `STT_AUDIO_TRANSCRIBE` | `recognizer_loop:transcribe.response` with `transcriptions` and `lang` |
| `STT_AUDIO_HANDLE` | `recognizer_loop:utterance` goes to the agent |
| `recognizer_loop:b64_audio` | `recognizer_loop:utterance` goes to the agent |
| `recognizer_loop:b64_transcribe` | `recognizer_loop:b64_transcribe.response` with `transcriptions` and `lang` |
| `speak:synth` | A `TTS_AUDIO` payload with `lang`, `file_name` and `utterance` in its metadata |
| `speak:b64_audio` | `speak:b64_audio.response` with the data of the request and `audio` |
| `ovos.utterance.speak.b64` | `ovos.audio.speech`. With `"listen": true`, `ovos.mic.listen` follows. |

A dialog transformer can add keys to the metadata of a `TTS_AUDIO` payload.

## Failure answers

Each request gets an answer when there is no result. A transcription with no word does not go to the agent.

| Request | The plugin failed | No words |
| :--- | :--- | :--- |
| `STT_AUDIO_TRANSCRIBE` | `recognizer_loop:transcribe.response`, empty `transcriptions`, `"error": "stt_failed"` | The same with no `error` |
| `STT_AUDIO_HANDLE`, `RAW_AUDIO`, `recognizer_loop:b64_audio` | `recognizer_loop:speech.recognition.unknown`, `"error": "stt_failed"` | The same type with no data |
| `recognizer_loop:b64_transcribe` | `recognizer_loop:b64_transcribe.response`, empty `transcriptions`, `"error": "stt_failed"` | The same with no `error` |
| `speak:synth` | `speak:synth.error` with `utterance` | |
| `speak:b64_audio` | `speak:b64_audio.response`, `"audio": null` | |
| `ovos.utterance.speak.b64` | `ovos.audio.speech`, `"audio": null` | |

A TTS engine that writes an empty file is a failure.

The plugin accepts 16000 Hz with a sample width of 2 bytes. For another format, the answer carries
`"error": "unsupported_audio_format"`, `"sample_rate": 16000` and `"sample_width": 2`. These fields come in
`recognizer_loop:speech.recognition.unknown`, also for `STT_AUDIO_TRANSCRIBE`. For `recognizer_loop:b64_transcribe`,
they come in its `.response`. A refused microphone stream gets one answer, not one for each chunk. A chunk with a
correct format resets this.

`recognizer_loop:b64_audio` gets `"error": "backend_unavailable"` when the plugin cannot reach the client database or
the agent bus of the client.

## Microphone stream

The first chunk of a client starts a listener for that client
([ovos-simple-listener](https://github.com/OpenVoiceOS/ovos-simple-listener)). The listener stops when the client
disconnects.

```mermaid
sequenceDiagram
    participant S as satellite
    participant P as plugin
    participant A as agent
    S->>P: RAW_AUDIO chunks
    Note over P: wake word
    P->>S: mycroft.audio.play_sound
    P->>S: recognizer_loop:wakeword
    P->>S: recognizer_loop:record_begin
    Note over P: VAD finds the end of the command, then STT
    P->>S: recognizer_loop:utterance
    P->>A: recognizer_loop:utterance
    P->>S: recognizer_loop:record_end
```

The server sends each listener event to the client. The utterance also goes to hivemind-core as a message of that
client, so the permissions of the client apply.

With the default values of `SimpleListener`, a command ends after 1.5 seconds of silence, when 1 second or more has
passed. It ends after 8 seconds at the latest.

The chunks of a client wait in a queue of 200 chunks. When the queue is full, the plugin drops the oldest chunk.

## STT requests and threads

hivemind-core calls the binary handlers on the thread that serves every connection. One thread of the plugin transcribes
the `STT_AUDIO_TRANSCRIBE` and `STT_AUDIO_HANDLE` requests, one at a time, in the order they came.

- For `STT_AUDIO_TRANSCRIBE`, the connection thread does not wait. Other messages continue while the STT runs.
- For `STT_AUDIO_HANDLE`, the connection thread waits until the utterance is on the agent bus. A message that the client
  sends after its audio cannot arrive before the speech. Other connections wait too.
- When 8 requests wait, the connection thread waits for a free place.

A refused format gets its answer at once. That answer can arrive before the answers to earlier requests.

## Ordinary-message requests and threads

hivemind-core offers each message of a client to the plugin before it puts the message on the agent bus. The plugin
takes the five message types above, so another service on the agent bus does not answer them a second time.

- Each client has one thread for STT requests and one thread for speech requests. Each thread keeps the order. A long
  speech synthesis does not delay the next command.
- One of these STT requests at a time uses the STT plugin, for all clients.
- The waiting requests of one client can use 16 MiB on each of the two threads. A request that would pass this limit
  gets the failure answer of its type at once. When nothing waits, one request of any size is accepted.
- The answer goes to the connection that asked. When that connection closes, its waiting requests are dropped. A
  `recognizer_loop:b64_audio` request still runs, unless the access key of the client is revoked.
- A message that the client sends after `recognizer_loop:b64_audio` can reach the agent before the utterance. When the
  order is important, use `STT_AUDIO_HANDLE`.

This needs hivemind-core 5.4.22a1 or later. With an earlier release, the messages go on the agent bus. The plugin
answers them from there, and another service on that bus can answer them too. The bus client gives
`ovos.utterance.speak.b64` to the plugin as `speak:b64_audio`. The answer is then `speak:b64_audio.response`, and no
`ovos.mic.listen` follows. This needs the `emit_legacy` setting of the bus client, which is on by default.

## TTS

The TTS engine runs one synthesis at a time, for all clients. A sentence in the TTS cache needs no engine and does not
wait. A request goes before each prefetch that has not started.

## Language

The STT language of one recording is the first of these:

1. `lang` of the request.
2. The language that an audio transformer detects.
3. The language of the STT plugin.

The answer and the utterance carry that language. The session language of the client does not set it. The microphone
stream uses the language of the STT plugin. Set `lang` in the `stt` block to choose it.

A speech request uses `lang` of the message. Without it, the plugin uses the session language of the client.

---

[← Prev](configuration.md) · [Home](index.md) · [Next →](operations.md)
