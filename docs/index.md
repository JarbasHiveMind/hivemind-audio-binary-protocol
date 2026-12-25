# hivemind-audio-binary-protocol documentation
<!-- agent-hint
covers: the reading order of the documentation pages
source: hivemind_audio_binary_protocol/protocol.py, docs/
generated: no
verify: python3 docs/check_examples.py
see: ../README.md
-->

Give a satellite with a microphone and no speech engine a voice interface: the HiveMind server does the speech work.

```mermaid
flowchart LR
    S[satellite] -- audio --> P[this plugin in hivemind-core]
    P -- utterance --> A[agent]
    A -- speak --> S
    S -- speak:synth --> P
    P -- TTS audio --> S
```

The [README](../README.md) gives the install command and the first configuration.

| Page | What you get there |
| :--- | :--- |
| [Configuration](configuration.md) | Each key, the `mycroft.conf` fallback, transformers, TTS prefetch |
| [Audio flow](audio_flow.md) | Each request, its answer and its failure answer, threads and order |
| [Operations](operations.md) | Client permissions, audio format, load, log messages |
