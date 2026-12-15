# Early skill: start a read-only answer when the words exist

**Off by default, and it starts nothing until an operator lists the intents.** Read the caveats before turning it on.

## Caveats first

- Not run on a hub. Everything here is read from code and measured in an in-process test rig with a stand-in for
  ovos-core (`tests/e2e/test_early_skill.py`). It needs a canary on one real hub and one Mini before it is a default.
- The saving is the satellite's round trip for the question (60 to 110 ms, measured on a Mini in
  `thalovant-esp32: docs/latency-levers.md`), and only for turns whose intent is on the list. A turn that is not on
  the list pays nothing and loses nothing.
- Which intents are safe is a judgement about each skill's handler. The list below was read from the skills' code,
  not tested on a hub. A skill that changes later can make a listed intent unsafe: re-read it when it changes.
- A dropped early run is still a run: ovos-core's session (active skills, intent context) may have moved. For a
  read-only intent this means at most a stale "active skill"; see [Residual risks](#residual-risks).

## What it does

A Thalovant Mini asks for its words (`stt:transcribe`), waits for 600 ms of quiet to be sure the person has
finished, and only then sends the question (`recognizer_loop:utterance`). The hub's intent match, the skill and the
reply's TTS start after that round trip. With `early_skill` on, the hub starts them when the words exist:

1. `_transcribe_and_reply` sends the words to the satellite as before, then calls `EarlyTurns.start` (a few hundred
   microseconds on the STT thread; the rest runs on `early-skill` threads).
2. `EarlyTurns._probe` asks ovos-core `intent.service.intent.get`, which never runs a handler, with the session
   the real question will have (`_install_client_session`) and a context copied from the satellite's previous
   question, so its place, region and units are the satellite's own.
3. If the probed intent is on `early_skill_allow`, the hub injects the question itself (`_early_message`) under a
   request id of its own (`early-...`). Everything ovos-core sends back for that id is **held**:
   `HiveMindClientConnection.send` is wrapped (`_tapped_send`, `EarlyTurns.intercept`) and keeps those messages.
4. Anything that listens on the agent bus (a TTS prefetch such as the Thalovant fork's `handle_speak_prefetch`) sees
   the reply at once, since the hold sits between the bus and the connection, so a sentence can be synthesised while
   the satellite's question is still on its way. Without a prefetch, the saving is the intent match and the skill.
5. When the satellite's own question arrives (`EarlyTurns._inject_wrapper`, in front of
   `handle_inject_agent_msg`), `adopt` compares it to the early run. If it is the same question, the hub does not
   inject it again: it sends the held messages, and the later ones, with the question's own request ids
   (`request_id`, `thalovant_request_id`, `session.request_id`), in order.

## When an early run is dropped

Held messages are thrown away, and the run's late messages are swallowed for 30 s (`_dead`), when:

| Case | Counter in `EarlyTurns.stats` |
| --- | --- |
| the intent is not on the allow list | `not_allowed` |
| no intent matches | `no_match` |
| the probe fails or takes over `early_skill_probe_ms` | `probe_failed` |
| the question has other words, language, place, region, units or session | `mismatch` |
| the question arrives before the probe has answered | `ask_first` |
| no question within `early_skill_ttl_ms` (4 s) | `expired` |
| the hub's policy refused the early injection (quota, ACL): the refusal is swallowed, and the real question gets its own | `denied` |
| the run holds over 64 messages | `overflow` |
| a newer words message for the same connection, or the connection closed | `superseded` |
| the connection never asked before, so there is no context to copy | `no_context` |

Words are matched by a SHA-256 of the normalised text (`text_hash`: NFKC, case folded, edge punctuation dropped,
spaces collapsed) **and** a fingerprint of everything else in the question (`fingerprint`: language and the whole
context except the request ids and what the hub writes itself). A Mini that reports another place between the
words and the question gets a fresh run.

If the satellite strips its wake word from the words it asks about (the Mini does, `wake_strip` in
thalovant-esp32), list the word in `early_skill_wake_words`; otherwise a turn that started with the wake word never
matches and loses only the saving.

Nothing here logs or stores the words: logs carry run ids, counts and reasons.

## Configuration

In the plugin's config block ([Configuration](configuration.md)), or the environment:

| Key | Environment | Default | Meaning |
| --- | --- | --- | --- |
| `early_skill` | `HIVEMIND_AUDIO_EARLY_SKILL` | off | Switch the feature on. |
| `early_skill_allow` | `HIVEMIND_AUDIO_EARLY_SKILL_ALLOW` | none | List (or comma string) of `fnmatch` patterns on an intent's `skill_id` or `skill_id:intent_name`. **Nothing is started that is not matched.** |
| `early_skill_ttl_ms` | | 4000 | How long a run waits for the question. |
| `early_skill_probe_ms` | | 500 | Longest wait for `intent.service.intent.get`. |
| `early_skill_wake_words` | `HIVEMIND_AUDIO_EARLY_SKILL_WAKE_WORDS` | none | Wake words to strip from the transcription, as the satellite does. |

## Which intents may be listed

Read from the skills' handlers (workspace copies, 2026-12-15). Read-only means: the handler computes and speaks, and
writes nothing a second run or a dropped run could leave behind.

| Skill | Handlers | Verdict | Why |
| --- | --- | --- | --- |
| `thalovant-skill-date-time` | 24 (`time.*`, `date.*`, `day.*`, `week.*`, `month.*`, `year.*`, `timezone`, `days.until`, help) | list | `_answer` only reads the clock and the message's location and speaks; no settings write, no bus emit. The time is the time of the early run (at most `early_skill_ttl_ms` stale) |
| `thalovant-skill-weather` | 17 (`current`, `forecast`, `temperature`, `umbrella`, `wind`, `snow`, ...) | list | Fetches and speaks; no writes. The fetch overlaps the satellite's round trip, so it gains most |
| `thalovant-skill-guide` | about 20 (who made you, what is a hub, ...) | list | Static answers |
| `thalovant-skill-pop-facts` | 16 | **do not list** | emits `recognizer_loop:utterance` itself (`__init__.py` line 1246) |
| `thalovant-skill-on-this-day` | 2 | **do not list** | `_remember` keeps follow-up state (`__init__.py` line 1133) |
| `thalovant-skill-news` | 5 | **do not list** | `_remember_stream` keeps the stream for the follow-up; starts audio |
| `thalovant-skill-joke-garden` | 2 | **do not list** | `_remember_followup`, party-mode state |
| `thalovant-skill-recall` | 6 | **do not list** | reads and `forget.intent` writes the history |
| timer, alarm, reminder, stopwatch, lists, memory, home, volume, media, interaction-modes | | **never** | they change something |

So, by handler count, about 60 of the roughly 190 handlers in the skills read are listable, about a third; how many
**turns** that is depends on what people ask, which no log was read for. Suggested starting list:

```
early_skill_allow:
  - thalovant-skill-date-time.thalovant:*
  - thalovant-skill-weather.thalovant:*
  - thalovant-skill-guide.thalovant:*
```

## Measurements

| What | Value | How |
| --- | --- | --- |
| The satellite's round trip for the question | 60 to 110 ms | thalovant-esp32 `docs/latency-levers.md`, three logged turns: one way to the hub's edge 48 to 93 ms, the ask built 14 to 17 ms |
| Hub bus path of a padatious-matched command (intent + skill's first sentence) | 17.8 ms median, 169 ms worst | hub-intent-latency study, 65 turns, production core and plugins on a loaded laptop |
| Same for weather (without the real fetch) | 38.9 ms median | same study |
| Intent-only probe | 1 to 26 ms | same study |
| Code added on the STT thread | 0.2 ms median, 1.4 ms worst | this rig, 20 turns |
| Hub-side code between the satellite's question and the reply (adopted) | 1.8 ms vs 2.4 ms without early | this rig with an instant core, so it shows only that the hold and the renaming cost under a millisecond |

What the lever saves on a listed turn: with a TTS prefetch, the sentence's synthesis (97 to 956 ms of phoonnx) starts one
satellite round trip sooner (60 to 110 ms); with or without, the intent match and the skill (18 to 40 ms, more for weather's fetch) are done by the
time the question arrives. Not measured on a hub or a board.

## Residual risks

- The probe and the early injection are two matches. If the session changes between them (a concurrent turn on the
  same session activating a skill, for instance), the injection can match another intent than the one the probe
  allowed. The window is tens of milliseconds and needs a second turn on the same session; the allowed intents
  have no side effects, but a *different* intent starting is exactly what the allow list was meant to prevent.
  This is why a canary should watch ovos-core's matched-intent log for early ids.
- A dropped run (words changed) leaves ovos-core's session as that intent left it: active skills, intent context.
- The quota policy counts the early injection. A question dropped and asked again counts twice.
- The hold wraps `HiveMindClientConnection.send` for the whole process and the injection on one `hm_protocol`
  instance, as `stt_incremental` wraps `HiveMindClientConnection.decode`. Both are restored by
  `AudioBinaryProtocol.stop_early`.
