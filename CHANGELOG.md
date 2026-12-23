# Changelog

## [2.3.1a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.3.1a1) (2026-12-23)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.3.0a1...2.3.1a1)

**Merged pull requests:**

- fix: answer every audio request and inject no empty utterance [\#81](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/81) ([openvoiceos-bot](https://github.com/openvoiceos-bot))

## [2.3.0a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.3.0a1) (2026-12-22)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.2.3a2...2.3.0a1)

**Merged pull requests:**

- feat: TTS prefetch and binary STT off the transport thread, by goldyfruit [\#79](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/79) ([openvoiceos-bot](https://github.com/openvoiceos-bot))

## [2.2.3a2](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.2.3a2) (2026-11-13)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.2.3a1...2.2.3a2)

**Merged pull requests:**

- test\(e2e\): the uplink STT cells send PCM, not a WAV container [\#70](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/70) ([openvoiceos-bot](https://github.com/openvoiceos-bot))

## [2.2.3a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.2.3a1) (2026-11-13)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.2.2a1...2.2.3a1)

**Merged pull requests:**

- fix\(ci\): set test\_path so the build test actually runs the tests [\#69](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/69) ([openvoiceos-bot](https://github.com/openvoiceos-bot))

## [2.2.2a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.2.2a1) (2026-09-10)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.2.1a1...2.2.2a1)

**Closed issues:**

- Add hivescope binary-protocol e2e \(currently 0 tests\) [\#45](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/issues/45)

**Merged pull requests:**

- fix: validate hotwords/wake\_word at AudioBinaryProtocol construction [\#67](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/67) ([openvoiceos-bot](https://github.com/openvoiceos-bot))

## [2.2.1a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.2.1a1) (2026-09-03)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.2.0a4...2.2.1a1)

**Merged pull requests:**

- fix: bound audio queue, guard b64 STT format+decode, drop version caps [\#65](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/65) ([JarbasAl](https://github.com/JarbasAl))

## [2.2.0a4](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.2.0a4) (2026-08-15)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.2.0a3...2.2.0a4)

**Merged pull requests:**

- docs: add AGENTS.md with per-repo agent conventions [\#63](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/63) ([JarbasAl](https://github.com/JarbasAl))

## [2.2.0a3](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.2.0a3) (2026-08-10)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.2.0a2...2.2.0a3)

**Merged pull requests:**

- docs: correct claims that no longer match the code [\#61](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/61) ([JarbasAl](https://github.com/JarbasAl))

## [2.2.0a2](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.2.0a2) (2026-08-10)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.2.0a1...2.2.0a2)

**Merged pull requests:**

- chore\(ci\): drop the broken, redundant Dependabot config [\#59](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/59) ([JarbasAl](https://github.com/JarbasAl))

## [2.2.0a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.2.0a1) (2026-08-10)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.8a2...2.2.0a1)

**Merged pull requests:**

- feat: canonical transformer runners + audio/tts transformer pipelines [\#48](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/48) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.8a2](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.8a2) (2026-08-10)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.8a1...2.1.8a2)

**Merged pull requests:**

- fix: refuse a RAW\_AUDIO stream in a format we can not process [\#54](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/54) ([JarbasAl](https://github.com/JarbasAl))
- docs: drop misleading listener terminology [\#53](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/53) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.8a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.8a1) (2026-08-04)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.7a1...2.1.8a1)

**Merged pull requests:**

- fix\(deps\): allow hivemind-bus-client 1.x [\#55](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/55) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.7a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.7a1) (2026-08-03)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.6a4...2.1.7a1)

**Merged pull requests:**

- fix: reject STT audio in an unsupported format [\#51](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/51) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.6a4](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.6a4) (2026-07-31)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.6a3...2.1.6a4)

**Merged pull requests:**

- docs: rewrite README in Simplified Technical English [\#49](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/49) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.6a3](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.6a3) (2026-06-23)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.6a2...2.1.6a3)

**Merged pull requests:**

- test: add hivescope e2e binary audio suite [\#46](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/46) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.6a2](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.6a2) (2026-06-20)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.6a1...2.1.6a2)

**Merged pull requests:**

- build: modernize packaging \(pyproject\) + CI \(gh-automations\) [\#43](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/43) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.6a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.6a1) (2026-06-05)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.5...2.1.6a1)

**Merged pull requests:**

- docs: zero-to-hero README and /docs coverage [\#40](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/40) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.5](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.5) (2026-03-04)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.5a3...2.1.5)

**Merged pull requests:**

- Release 2.1.5a3 [\#38](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/38) ([github-actions[bot]](https://github.com/apps/github-actions))

## [2.1.5a3](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.5a3) (2026-03-04)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.5a2...2.1.5a3)

**Merged pull requests:**

- chore\(deps\): update dependency hivemind-core to v4 [\#34](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/34) ([renovate[bot]](https://github.com/apps/renovate))

## [2.1.5a2](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.5a2) (2026-02-03)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.5a1...2.1.5a2)

**Merged pull requests:**

- chore\(deps\): update actions/setup-python action to v6 [\#33](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/33) ([renovate[bot]](https://github.com/apps/renovate))
- chore\(deps\): update actions/checkout action to v6 [\#31](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/31) ([renovate[bot]](https://github.com/apps/renovate))

## [2.1.5a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.5a1) (2026-01-23)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.4a1...2.1.5a1)

**Merged pull requests:**

- Release 2.1.5a1 [\#37](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/37) ([github-actions[bot]](https://github.com/apps/github-actions))
- fix: keep session\_id [\#35](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/35) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.4a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.4a1) (2025-12-18)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.3...2.1.4a1)

**Merged pull requests:**

- chore: Configure Renovate [\#29](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/29) ([renovate[bot]](https://github.com/apps/renovate))

## [2.1.3](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.3) (2025-12-14)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.3a1...2.1.3)

## [2.1.3a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.3a1) (2025-12-14)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.2...2.1.3a1)

**Merged pull requests:**

- Update ovos-plugin-manager version constraint [\#27](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/27) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.2](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.2) (2025-04-14)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.2a1...2.1.2)

**Merged pull requests:**

- Release 2.1.2a1 [\#26](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/26) ([github-actions[bot]](https://github.com/apps/github-actions))

## [2.1.2a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.2a1) (2025-04-14)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.1...2.1.2a1)

**Merged pull requests:**

- fix: wakeword key [\#25](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/25) ([JarbasAl](https://github.com/JarbasAl))

## [2.1.1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.1) (2025-02-03)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.1.0...2.1.1)

## [2.1.0](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.1.0) (2024-12-29)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/3.0.0a1...2.1.0)

## [3.0.0a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/3.0.0a1) (2024-12-29)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.0.0...3.0.0a1)

**Breaking changes:**

- refactor!: provide protocol plugin only [\#23](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/23) ([JarbasAl](https://github.com/JarbasAl))

## [2.0.0](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.0.0) (2024-12-28)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/2.0.0a1...2.0.0)

**Merged pull requests:**

- Release 2.0.0a1 [\#22](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/22) ([github-actions[bot]](https://github.com/apps/github-actions))

## [2.0.0a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/2.0.0a1) (2024-12-28)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/1.0.0...2.0.0a1)

**Breaking changes:**

- feat!:hpm [\#21](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/21) ([JarbasAl](https://github.com/JarbasAl))

## [1.0.0](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/1.0.0) (2024-12-28)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/1.0.0a1...1.0.0)

**Merged pull requests:**

- Release 1.0.0a1 [\#20](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/20) ([github-actions[bot]](https://github.com/apps/github-actions))

## [1.0.0a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/1.0.0a1) (2024-12-28)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.4.1...1.0.0a1)

**Breaking changes:**

- refactor: hivemind-core 1.0.0 modernize [\#19](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/19) ([JarbasAl](https://github.com/JarbasAl))

## [0.4.1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.4.1) (2024-12-23)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.4.1a1...0.4.1)

**Merged pull requests:**

- Release 0.4.1a1 [\#18](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/18) ([github-actions[bot]](https://github.com/apps/github-actions))

## [0.4.1a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.4.1a1) (2024-12-23)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.4.0...0.4.1a1)

**Implemented enhancements:**

- speed up b64 encode/decode [\#16](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/issues/16)

**Merged pull requests:**

- performance: speed up b64 operations [\#17](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/17) ([JarbasAl](https://github.com/JarbasAl))

## [0.4.0](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.4.0) (2024-12-22)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.4.0a1...0.4.0)

**Implemented enhancements:**

- feature - transformer plugins [\#14](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/issues/14)

**Merged pull requests:**

- Release 0.4.0a1 [\#15](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/15) ([github-actions[bot]](https://github.com/apps/github-actions))

## [0.4.0a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.4.0a1) (2024-12-22)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.3.0...0.4.0a1)

**Merged pull requests:**

- feat: tranformer plugins [\#13](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/13) ([JarbasAl](https://github.com/JarbasAl))

## [0.3.0](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.3.0) (2024-12-21)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.3.0a1...0.3.0)

**Merged pull requests:**

- Release 0.3.0a1 [\#12](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/12) ([github-actions[bot]](https://github.com/apps/github-actions))

## [0.3.0a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.3.0a1) (2024-12-21)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.4...0.3.0a1)

**Merged pull requests:**

- feat: cli interface [\#11](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/11) ([JarbasAl](https://github.com/JarbasAl))

## [0.2.4](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.4) (2024-12-21)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.4a1...0.2.4)

**Merged pull requests:**

- Release 0.2.4a1 [\#10](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/10) ([github-actions[bot]](https://github.com/apps/github-actions))

## [0.2.4a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.4a1) (2024-12-21)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.3...0.2.4a1)

**Merged pull requests:**

- fix/update\_package [\#9](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/9) ([JarbasAl](https://github.com/JarbasAl))

## [0.2.3](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.3) (2024-10-30)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.3a1...0.2.3)

**Merged pull requests:**

- Release 0.2.3a1 [\#8](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/8) ([github-actions[bot]](https://github.com/apps/github-actions))

## [0.2.3a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.3a1) (2024-10-30)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.2...0.2.3a1)

**Merged pull requests:**

- fix:lazy load listener [\#7](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/7) ([JarbasAl](https://github.com/JarbasAl))

## [0.2.2](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.2) (2024-10-30)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.2a1...0.2.2)

**Merged pull requests:**

- Release 0.2.2a1 [\#6](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/6) ([github-actions[bot]](https://github.com/apps/github-actions))

## [0.2.2a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.2a1) (2024-10-30)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.1a1...0.2.2a1)

**Merged pull requests:**

- fix:utterances [\#5](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/5) ([JarbasAl](https://github.com/JarbasAl))

## [0.2.1a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.1a1) (2024-10-30)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.0...0.2.1a1)

**Merged pull requests:**

- Release 0.2.1a1 [\#4](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/4) ([github-actions[bot]](https://github.com/apps/github-actions))
- fix:snd [\#3](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/3) ([JarbasAl](https://github.com/JarbasAl))

## [0.2.0](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.0) (2024-10-30)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.2.0a1...0.2.0)

**Merged pull requests:**

- Release 0.2.0a1 [\#2](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/2) ([github-actions[bot]](https://github.com/apps/github-actions))

## [0.2.0a1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.2.0a1) (2024-10-30)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/0.1.0...0.2.0a1)

**Merged pull requests:**

- feat:binary handlers [\#1](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/pull/1) ([JarbasAl](https://github.com/JarbasAl))

## [0.1.0](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/tree/0.1.0) (2024-10-25)

[Full Changelog](https://github.com/JarbasHiveMind/hivemind-audio-binary-protocol/compare/d658b94ec1e77cfdf49dce7129122a85ff1b85c5...0.1.0)



\* *This Changelog was automatically generated by [github_changelog_generator](https://github.com/github-changelog-generator/github-changelog-generator)*
