# hivemind-audio-binary-protocol
<!-- agent-hint
covers: what the plugin does, how to install it, the server.json block and its keys
source: hivemind_audio_binary_protocol/protocol.py, pyproject.toml
generated: no
verify: python3 docs/check_examples.py
see: docs/index.md
-->

This plugin adds audio to [hivemind-core](https://github.com/JarbasHiveMind/HiveMind-core). It runs wake word detection,
voice activity detection (VAD), speech-to-text (STT) and text-to-speech (TTS) on the server. A satellite sends audio to
the server, and it gets text or synthesized speech back. The satellite needs no STT or TTS engine.

hivemind-core loads the plugin as its binary protocol, by the entry point name `hivemind-audio-binary-protocol-plugin`
of the group `hivemind.binary.protocol`.

## Install

Install the plugin in the environment that runs hivemind-core. The features on these pages are in prereleases, so keep
`--prerelease=allow`.

```bash
uv pip install --prerelease=allow hivemind-core hivemind-audio-binary-protocol \
    ovos-stt-plugin-server ovos-tts-plugin-server ovos-vad-plugin-silero ovos-ww-plugin-precise-onnx
```

The last four packages are the STT, TTS, VAD and wake word plugins that the default `mycroft.conf` names. You can use
other OpenVoiceOS plugins in their place.

## Configuration

Put this block in `~/.config/hivemind-core/server.json`, then restart `hivemind-core listen`:

```json
{
  "binary_protocol": {
    "module": "hivemind-audio-binary-protocol-plugin",
    "hivemind-audio-binary-protocol-plugin": {
      "stt": {"module": "ovos-stt-plugin-server"},
      "tts": {"module": "ovos-tts-plugin-server"},
      "vad": {"module": "ovos-vad-plugin-silero"}
    }
  }
}
```

| Key | Default | Effect |
| :--- | :--- | :--- |
| `stt` | none | The STT plugin. `module` names it. |
| `tts` | none | The TTS plugin. `module` names it. |
| `vad` | none | The VAD plugin. `module` names it. |
| `wake_word`, `wakeword` | `listener.wake_word` of `mycroft.conf` | The wake word of the microphone stream. |
| `hotwords` | `hotwords` of `mycroft.conf` | The wake word definitions. |
| `audio_transformers` | `[]` | Plugins that change the audio before STT. |
| `utterance_transformers` | `[]` | Plugins that change the transcription. |
| `metadata_transformers` | `[]` | Plugins that change the message context. |
| `dialog_transformers` | `[]` | Plugins that change the text before TTS. |
| `tts_transformers` | `[]` | Plugins that change the synthesized audio. |
| `tts_prefetch` | `false` | Starts the synthesis of a reply before the satellite asks for it. |

A block with content must have `stt`, `tts` and `vad`. When the block is absent or empty, the plugin reads all its
plugins from `mycroft.conf`. [Configuration](docs/configuration.md) gives the details.

With no `url` in the STT block and no `host` in the TTS block, the two server plugins above send audio and reply text to
public community servers. For private or offline operation, name your own servers or local plugins.

## Example: a microphone satellite

Add a client that may send the two message types of a
[microphone satellite](https://github.com/JarbasHiveMind/hivemind-mic-satellite), and start the server:

```bash
hivemind-core add-client --name my-mic-sat --allow recognizer_loop:utterance --allow speak:synth
hivemind-core listen
```

`add-client` prints the access key and the password for the satellite. The satellite streams its microphone to the
server. The server detects the wake word, transcribes the command and gives the utterance to the agent.

The audio must be 16 kHz 16-bit mono PCM with no file header. The server refuses another sample rate or width
([issue 83](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/issues/83)). It reads the header of a WAV
file as samples ([issue 85](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/issues/85)).

## Documentation

| Page | What you get there |
| :--- | :--- |
| [Configuration](docs/configuration.md) | Each key, the `mycroft.conf` fallback, transformers, TTS prefetch |
| [Audio flow](docs/audio_flow.md) | Each request, its answer and its failure answer, threads and order |
| [Operations](docs/operations.md) | Client permissions, audio format, load, log messages |
| [HiveMind community docs](https://jarbashivemind.github.io/HiveMind-community-docs/server/audio-binary-protocol/) | This plugin in a HiveMind mesh, with its satellites |

## License

Apache License 2.0. See [LICENSE](LICENSE).
