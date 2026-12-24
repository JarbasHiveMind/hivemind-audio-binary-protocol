# Audio Flow

## Overview

The plugin implements `BinaryDataHandlerProtocol` from `hivemind-plugin-manager`.
When a satellite sends a binary frame, `hivemind-core` dispatches it here based on
the `HiveMindBinaryPayloadType` tag in the frame.

Three inbound binary types are handled:

| Type | Handler | Description |
|---|---|---|
| Microphone audio chunks | `handle_microphone_input()` | Continuous raw PCM; feeds a per-client `SimpleListener`. |
| STT transcription request | `handle_stt_transcribe_request()` | One-shot; returns `recognizer_loop:transcribe.response`. |
| STT handle request | `handle_stt_handle_request()` | One-shot; injects `recognizer_loop:utterance` into the bus. |

Two outbound flows are triggered by OVOS bus events:

| Bus event | Handler | Description |
|---|---|---|
| `speak:synth` | `handle_speak_synth()` | Synthesise TTS; send binary WAV to client. |
| `speak:b64_audio` | `handle_speak_b64()` | Synthesise TTS; send Base64-encoded audio as a BUS message. |

## Microphone stream (full pipeline mode)

This is the mode used by `hivemind-mic-satellite`: the satellite streams raw
microphone chunks over an encrypted binary HiveMessage. The hub runs the full
WakeWord → VAD → STT pipeline.

```
satellite mic → binary frames → hub
                                  │
                                  └─ FakeMicrophone.queue
                                        │
                                        └─ SimpleListener (WakeWord + VAD + STT)
                                              │
                                              ├─ recognizer_loop:wakeword
                                              ├─ recognizer_loop:record_begin
                                              ├─ recognizer_loop:record_end
                                              └─ recognizer_loop:utterance
                                                        │
                                                        └─ forwarded back to satellite
                                                           + injected into agent bus
```

### Per-client listeners

Each connected satellite that sends microphone audio gets its own `SimpleListener`
instance (`AudioBinaryProtocol.listeners[client.peer]`). The listener is created on
the first audio frame and torn down when the client disconnects (via the
`ClientCallbacks.on_disconnect` hook).

Each listener has its own `FakeMicrophone` — a thread-safe queue that receives raw
PCM bytes from `handle_microphone_input()` and feeds them into the pipeline.

Shared plugin instances (`stt`, `tts`, `vad`) are reused across all per-client
listeners to avoid loading the same model once per satellite.

### FakeMicrophone

`FakeMicrophone` implements the `ovos_plugin_manager.templates.microphone.Microphone`
ABC. It exposes a `queue: Queue[Optional[bytes]]` — callers put raw PCM chunks in,
`SimpleListener` reads them via `read_chunk()`.

Default audio format expected:
- Sample rate: 16 000 Hz
- Sample width: 2 bytes (16-bit PCM)
- Channels: 1 (mono)

If the satellite sends a different format (different sample rate or width), the frame is
dropped and the client gets a `recognizer_loop:speech.recognition.unknown` BUS message
with `{"error": "unsupported_audio_format", "sample_rate": 16000, "sample_width": 2}`.
For a continuous microphone stream the refusal is sent once per peer, not once per chunk,
and the peer is cleared again as soon as it sends a supported frame. Sample rate
conversion is not implemented, so configure the satellite to match the hub's format.

## STT transcription request (one-shot mode)

The satellite sends a single binary frame tagged as an STT request, with or without
a language code (see [STT language](#stt-language)). The server:

1. Constructs an `AudioData` object from the raw bytes.
2. Runs `stt.transcribe(audio, lang)`.
3. Sends `recognizer_loop:transcribe.response` back to the same client with the
   transcription list and language.

This mode does **not** trigger the WakeWord pipeline and does **not** inject an
utterance into the bus. Use it when the satellite only needs a transcription without
triggering skills.

### STT thread

`hivemind-core` calls the binary handlers on its transport thread, the one
that reads and writes every connection of the server. Both one-shot handlers
check the stated format there. The transcription itself runs on the plugin's
STT thread (`SerialWorker` of `ASRHandler` in `asr_handler.py`, started by
`_stt_worker()` on first use).

For a transcription request the transport does not wait. It goes on serving the
other connections while the STT runs: their messages are read and the audio
sent to them is written. A handle request is different, and the transport waits
for it (see below).

One thread runs the transcriptions one at a time, in the order the frames
arrived, so a client gets its transcriptions in the order it sent its audio.
A refused audio format is the exception: the transport thread answers it at
once, so the refusal can arrive before the answers to requests that still wait.
When `STT_MAX_PENDING` (8) requests already wait, the transport thread blocks
on the next one until the STT thread takes one, so a peer can not queue
unbounded audio. An STT failure is answered rather than raised (raising made
`hivemind-core` close the connection with 1011): a transcription request gets
`recognizer_loop:transcribe.response` with `"transcriptions": []` and
`"error": "stt_failed"`, a handle request gets
`recognizer_loop:speech.recognition.unknown` with `"error": "stt_failed"`.

## STT handle request (one-shot + bus injection)

Like transcription, but after STT the plugin:

1. Runs the transcription through utterance transformers.
2. Runs the result through metadata transformers.
3. Injects `recognizer_loop:utterance` into the agent bus via
   `hm_protocol.handle_inject_agent_msg()`.

OVOS skills and the intent pipeline handle the utterance from there.

The transport thread waits until the utterance is on the agent bus. Messages
from one peer must reach the bus in the order received (HIVEMIND-BRIDGE-1 §6),
so a stop that the peer sends after its audio can not arrive before the speech.
The other connections are not served during this time, which includes the
transcriptions that are already queued.

## Answers without a result

Each request gets an answer, also when there is no result. A transcription without
a word is not sent to the agent.

| Request | The plugin failed | No words heard |
|---|---|---|
| STT transcription | `recognizer_loop:transcribe.response`, `"transcriptions": []`, `"error": "stt_failed"` | The same without `error` |
| STT handle, microphone stream, `recognizer_loop:b64_audio` | `recognizer_loop:speech.recognition.unknown`, `"error": "stt_failed"` | The same type with no data |
| `recognizer_loop:b64_transcribe` | `recognizer_loop:b64_transcribe.response`, `"transcriptions": []`, `"error": "stt_failed"` | The same without `error` |
| `speak:synth` | `speak:synth.error` with `utterance` | |
| `speak:b64_audio` | `speak:b64_audio.response`, the data of the request and `"audio": null` | |

A sample rate or width that the plugin cannot process gets
`recognizer_loop:speech.recognition.unknown` with
`"error": "unsupported_audio_format"`, `"sample_rate": 16000` and
`"sample_width": 2`. A `recognizer_loop:b64_transcribe` request gets those fields
in its response, with `"transcriptions": []`, and no other message.

A `speak:synth` or `speak:b64_audio` request whose TTS writes an empty file fails.

## STT language

For each STT request, the language is the first of these:

1. `lang` of the request.
2. The language that an audio transformer detects.
3. The language of the STT plugin (`stt.lang`), which is the default of the deployment.

The answer and the utterance carry that language. The session language of the
client does not set it. The microphone stream carries no `lang` and runs no audio
transformer, so it uses the language of the STT plugin.

TTS uses `lang` of the message, else the session language of the client.

## TTS flow

When OVOS emits `speak:synth` or `speak:b64_audio`, the plugin intercepts the
message, synthesises audio via `OVOSTTSFactory`, and sends the result back to
the client that originated the conversation:

```
OVOS skill → speak:synth → dialog transformers → TTS synth
                                                        │
                                                        └─ binary WAV → client
```

`speak:synth` returns a binary `HiveMindBinaryPayloadType.TTS_AUDIO` frame
with metadata: `{"lang": ..., "file_name": ..., "utterance": ...}`.

With `tts_prefetch: true`, a sentence is synthesised on a worker thread when
the server forwards `speak`. The TTS engine runs one synthesis at a time, and a
request goes before every prefetch that has not started. A sentence in the TTS
cache is sent at once. A request for a sentence that is not cached waits for a
synthesis that already runs.

`speak:b64_audio` returns a BUS message with `{"audio": "<base64>", ...}`.

## Base64 STT (b64 audio)

A client can also send `recognizer_loop:b64_audio` as a regular BUS message
(not a binary frame). The plugin handles this via `handle_audio_b64()`:

1. Decodes the Base64 audio.
2. Transcribes via STT.
3. Runs utterance transformers.
4. Emits `recognizer_loop:utterance` on the agent bus.

This path is used by clients that cannot send binary frames (e.g. HTTP transport
clients or the Web UI).

## Audio requests in ordinary messages

A client sends four audio requests as ordinary messages: `recognizer_loop:b64_audio`,
`recognizer_loop:b64_transcribe`, `speak:b64_audio` and `speak:synth`. The specification name of
`speak:b64_audio`, `ovos.utterance.speak.b64`, is the same request. Its answer is
`ovos.audio.speech`, and `ovos.mic.listen` comes after it when the request has `"listen": true`. The OVOS services
`ovos-dinkum-listener` and `ovos-audio` listen for some of them too. `hivemind-core` offers
each message of a client to `handle_agent_message()` first. The plugin takes the four
requests, and they do not reach the agent bus. So the client gets one answer, also when a
full OVOS runs on the same bus.

- The requests run on a thread of the plugin (`AgentRequests` in `agent_requests.py`). The
  transport does not wait for them.
- The transcription requests of one client run one at a time, in the order they came. The
  speech requests of one client do the same, on a second thread. So what the user says does
  not wait for the synthesis of a long answer.
- One of these requests at a time uses the STT plugin, and the TTS engine runs one synthesis
  at a time. The other clients wait during this time. So an engine that hangs stops the
  transcriptions, or the speech, of all clients. A sentence in the TTS cache does not wait.
- The requests that wait can use 16 MiB for each client and each of the two threads. A request over this limit gets the
  failure answer of its type at once. The number of requests has no limit, because a
  long answer is one speech request for each sentence.
- Answers stay with the connection that asked. When it closes, its waiting requests are
  dropped. Only `recognizer_loop:b64_audio` still runs, and its utterance goes to the bus of
  that client. It is dropped too when the access key was revoked.
- The order holds between the requests. A message for the agent that a client sends after
  `recognizer_loop:b64_audio` can reach the agent before the utterance. Use the binary STT
  handle request when the order matters.
- When the agent bus is down, `recognizer_loop:b64_audio` gets
  `recognizer_loop:speech.recognition.unknown` with `"error": "backend_unavailable"`.
  The other three requests do not need the bus.

A `hivemind-core` that does not offer messages emits the requests on the agent bus. The
plugin also listens there, and it then answers a request that an OVOS service answers too.
On that path, `speak:synth` waits on the thread that delivers every bus message, so no
satellite gets a bus message during a synthesis.

---
[Home](../README.md) · [Configuration →](configuration.md)
