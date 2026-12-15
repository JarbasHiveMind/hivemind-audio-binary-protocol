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

The satellite sends a single binary frame tagged as an STT request with a language
code. The hub:

1. Constructs an `AudioData` object from the raw bytes.
2. Runs `stt.transcribe(audio, lang)`.
3. Sends `recognizer_loop:transcribe.response` back to the same client with the
   transcription list and language.

This mode does **not** trigger the WakeWord pipeline and does **not** inject an
utterance into the bus. Use it when the satellite only needs a transcription without
triggering skills.

### STT thread

`hivemind-core` calls the binary handlers on its transport thread, the one
that reads and writes every connection of the hub. Both one-shot handlers only
check the stated format there; the transcription itself runs on the plugin's
STT thread (`SerialWorker` of `ASRHandler` in `asr_handler.py`, started by
`_stt_worker()` on first use). The
transport goes on serving the other connections while the STT runs: their
messages are read and the audio sent to them is written.

One thread runs the transcriptions one at a time, in the order the frames
arrived, as the transport thread did, so a client gets its replies in the
order it sent its audio. When `STT_MAX_PENDING` (8) requests already wait, the
transport thread blocks on the next one until the STT thread takes one, so a
peer can not queue unbounded audio. An STT failure is answered rather than
raised (raising made `hivemind-core` close the connection with 1011): a
transcription request gets `recognizer_loop:transcribe.response` with
`"transcriptions": []` and `"error": "stt_failed"`, a handle request gets
`recognizer_loop:speech.recognition.unknown` with `"error": "stt_failed"`.

### Incremental STT (`stt_incremental`)

A satellite that sends its question as one binary message (`STT_AUDIO_TRANSCRIBE` or `STT_AUDIO_HANDLE`) sends it in
Noise chunks while the person is still finishing the sentence (a Thalovant Mini: 3200 bytes, 100 ms of audio, per
chunk, ending with 300 ms of quiet). `NoiseTransport.decrypt_frame` in hivemind-bus-client buffers the chunks and
hands hivemind-core the message only when the last one is in, so the recogniser used to start after the upload.

With `stt_incremental` on (off by default), `hivemind_audio_binary_protocol/incremental.py` follows the chunks:

1. `install_tap()` wraps `HiveMindClientConnection.decode`. After each chunk that only advanced a reassembly it
   hands the buffer to `IncrementalSTT.on_partial()` on the transport thread (a header parse on the first chunk, then
   0.13 ms of arithmetic per 100 ms of audio). A failure in the tap is logged once and that connection is
   transcribed whole.
2. `parse_stream_header()` reads the WIRE-1 frame header from the first chunk: only STT payload types at 16 kHz
   16-bit are followed. `QuietTracker` follows the level of the audio; once speech has been heard and the stream
   has been quiet for `stt_incremental_quiet_ms`, `IncrementalSTT` starts a speculative transcription of the audio
   received so far. It runs on a pool of its own (`stt-spec` threads), never on the STT thread and never in the
   prefetch pool.
3. When the upload ends, `ASRHandler` (behind `handle_stt_*_request`) asks `IncrementalSTT.take()` whether the latest speculation stands
   for it: its audio must be the exact beginning of the upload and only quiet may follow (at most
   `stt_incremental_max_tail_ms`). If so, the STT thread waits for that transcription and answers with it. If not
   (the person spoke again, the speculation failed, the stream was not followed) the whole upload is transcribed
   exactly as before.

A hit answers the satellite with the same message, in the same order, as the one-shot path. A question with a
long pause inside it can start up to `stt_incremental_max_speculations` speculations; the ones not used are paid
for and thrown away. Audio transformers in the config switch the feature off (they may change the audio or pick
the language from all of it). `IncrementalSTT.stats` counts how uploads ended (`hits`, `speech_again`,
`not_followed`, `failed`, `empty`, `language_off`, `backed_off`, `refused`); nothing said is logged, and the counters are
written to the log every 50 uploads.

Which questions are followed and when the feature steps aside:

- `stt_incremental_langs` (environment `HIVEMIND_AUDIO_STT_INCREMENTAL_LANGS`, a list or a comma separated string)
  names the languages whose uploads are followed, by primary subtag (`fr` stands for `fr-FR` and `fr_CA`). An
  upload whose metadata names another language, or none, is transcribed whole. The default is the list in
  `incremental.PROVEN_LANGS`; `*` follows every language.
- A speculation that returns no text is not used: the upload is transcribed whole (`empty`).
- The end of the upload waits at most `stt_incremental_wait_ms` for its speculation; after that the upload is
  transcribed whole and the speculation's answer is ignored (`failed`).
- A speculation that fails or takes longer than `stt_incremental_slow_ms` switches speculations off for
  `stt_incremental_cooldown_s` (`backed_off` counts the uploads that were not followed in that time), and
  `stt_incremental_max_pending` bounds the speculations in flight across the hub.
- Requests per upload: at most `stt_incremental_max_speculations` speculative requests plus one whole-upload request
  when no speculation can be used, which is three with the defaults. `stt_incremental_max_pending` and the
  cool-down count speculative requests only; the whole-upload fallback is always made.
- Before its first speculation an upload is put to the hub's binary admission (`policy_chain.review_binary` on the
  audio so far); a refusal ends the following of that upload (`refused`), so the recogniser never hears audio the hub
  would refuse. A hub without that chain follows nothing. Only connections of the hub this protocol serves are
  followed, although the tap sees every connection in the process. An upload longer than five minutes is not followed.

## STT handle request (one-shot + bus injection)

Like transcription, but after STT the plugin:

1. Runs the transcription through utterance transformers.
2. Runs the result through metadata transformers.
3. Injects `recognizer_loop:utterance` into the agent bus via
   `hm_protocol.handle_inject_agent_msg()`.

OVOS skills and the intent pipeline handle the utterance from there.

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

---
[Home](../README.md) · [Configuration →](configuration.md)
