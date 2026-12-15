# Release on complete: tell a satellite its question is finished

**Off by default, and it changes nothing until an operator switches it on and a satellite is built to read it.** Read
the caveats first.

## Caveats first

- Measured on made-up speech only: text-to-speech sentences, cut at every word boundary, transcribed by parakeet
  (`nemo-parakeet-tdt-0.6b-v3`, int8, on a laptop CPU). No person's voice was used, no hub ran, no Mini ran this. The
  figures say how often a rule fires on the text of a question cut at a pause; they do not say how often real people
  pause where.
- The saving exists only when the hub's words come back before the satellite's confirm window (600 ms of quiet on a
  Thalovant Mini) is over. With today's STT (words about 600 to 900 ms after speech ends) the saving is zero. It becomes
  real with speculative STT (`stt_incremental`, words about 350 ms after speech ends).
- The text rule alone lets through about four in ten of the pauses inside a question (table below). That is not a cut:
  the satellite undoes an early release when the person speaks again before its window is over, and asks the whole
  question anew. What it costs is a skill started on a part of a question. The rule that brings it under half a
  percent of turns needs the STT server to report how sure it is that the sentence ended, which it does not today
  (its confidence is 1.0 for every answer).
- The per-language lists of words that cannot end a request are written from the languages' grammar. They were
  measured on 15 of the Mini's 28 languages (11 of them read well); the other 13 are outside parakeet's 25 languages and
  untested, and Thai has no list at all and is never released. By default only the 11 measured languages get a flag.

## What it does

`ASRHandler._transcribe_and_reply` (`hivemind_audio_binary_protocol/asr_handler.py`) sends the words as before. With
`release_on_complete` on, the `recognizer_loop:transcribe.response` data also carries `"complete": true` or `false`:

```json
{"transcriptions": [["What time is it?", 1.0]], "lang": "en-US", "complete": true}
```

A satellite that does not know the key ignores it. The key is absent when the setting is off, when the language is
outside `release_langs`, or when there are no words. A Thalovant Mini built with `THALOVANT_RELEASE_ON_COMPLETE`
acts on words flagged complete as soon as its quiet has lasted `THALOVANT_RELEASE_MIN_QUIET_MS` (300 ms), instead of
at the end of its 600 ms window ([thalovant/thalovant-esp32: docs/latency-levers.md], "Release on complete").

## The rule (`hivemind_audio_binary_protocol/completeness.py`, `is_complete`)

All of these, in this order; the first that fails is the `reason` (a short code, safe to log; the words are never
logged):

| # | Rule | Reason when it fails |
| --- | --- | --- |
| 1 | the language has a list (`supported`; Thai has none) | `unsupported_language` |
| 2 | the text is not empty | `empty` |
| 3 | an intent probe, when one ran, matched (`intent_matched`; it can only take a yes back) | `no_intent` |
| 4 | `release_min_confidence` (0 = ignore) is met by the STT's confidence | `low_confidence` |
| 5 | the text does not end in an ellipsis (`...`, `…`) | `ellipsis` |
| 6 | the text ends with `. ? !` or their full-width, Arabic or Devanagari forms (`release_require_punctuation`, on) | `no_terminal` |
| 7 | at least `release_min_words` words (2), or 4 characters for zh, ja, th | `too_short` |
| 8 | the last word is not a number (`5`, `7:30`): the unit is still to come | `trailing_number` |
| 9 | the last word is not in the language's list of words that cannot end a request (an article, preposition, conjunction, auxiliary, possessive or question word: `STOPWORDS`); for zh, ja, ko the text does not end with a stop-listed particle | `trailing_function_word` |

The rule says no more often than it needs to: a request that ends in a stop-listed word loses the saving, and is
never released early for it.

## Settings

In the plugin's config block, or the environment ([Configuration](configuration.md)):

| Key | Environment | Default | Meaning |
| --- | --- | --- | --- |
| `release_on_complete` | `HIVEMIND_AUDIO_RELEASE_ON_COMPLETE` | off | Add `complete` to the transcription answer. |
| `release_langs` | `HIVEMIND_AUDIO_RELEASE_LANGS` | empty: `MEASURED_LANGS` (en fr de es it pt nl pl ru cs uk) | List or comma string of language codes to flag; `*` for every language with a rule. |
| `release_min_words` | | 2 | Fewest words. |
| `release_require_punctuation` | | true | Demand a sentence-final mark. Off, a trailing comma or dash still says no. |
| `release_min_confidence` | | 0 | Lowest STT confidence (0 to 1) accepted; 0 ignores it. See below. |

`ASRHandler.release_counts` counts the answers flagged `True` and `False`; nothing else is kept.

## Results

### Method

Sentences: 40 made-up everyday requests per language (15 languages; 30 new, 10 from an earlier audit), voiced by the
public phoonnx; the other 13 languages 10 sentences each. Each sentence was played at one of three speeds (0.9, 1.0, 1.1,
speed and pitch together, standing for other speakers), given 250 ms of room noise in front, and cut after each word k
(k from 1 to n-1) at the quietest 10 ms near the word's end, so that the person "pauses after word k"; the cut is
followed by 200 ms of quiet (the Mini's early close) and transcribed by parakeet through `onnx-asr` (int8, CPU), which is
what the hub's STT serves. The full sentence is transcribed the same way. A rule "releases" a pause when it says
complete for the cut's text, unless that text is the whole sentence's own text. Intervals are 95 %, bootstrapped over
sentences (the pauses of one sentence are not independent). The scripts and raw lines
(`prefixes.py`, `analyse.py`, `tables.py`, `clean.jsonl`) are in `~/.cache/agent-tmp/release-exp/` on the laptop that
made them; the cut audio is not kept.

### The rule against the others (11 languages parakeet reads well: en fr de es it pt nl pl ru cs uk; clean; 440 sentences)

| Rule | Released when the person was done (coverage), % | Released at a pause inside the question, % of pauses |
| --- | --- | --- |
| any words (no rule: a shorter window) | 100 | 78.1 [76.0, 80.2] |
| terminal mark only | 97.9 [96.6, 99.1] | 57.9 [55.5, 60.1] |
| stop-list and word count, no mark | 95.9 [94.1, 97.7] | 48.1 [46.2, 50.2] |
| **the rule** (mark, stop-list, words, number) | 94.8 [92.5, 96.8] | 43.4 [41.4, 45.5] |
| the rule and end-mark probability >= 0.75 | 78.8 [74.9, 82.3] | 12.0 [10.6, 13.5] |
| the rule and probability >= 0.85 | 69.0 [64.5, 73.1] | 7.7 [6.5, 9.0] |
| the rule and probability >= 0.90 | 65.1 [60.7, 69.3] | 5.6 [4.6, 6.7] |

About four in ten pauses are released by the text rule. Most are a first half that is a request in itself ("Turn on the fan."
then "and open the window"); the rule cannot know, and neither could an intent match with every slot filled. A pause after a
comma is the worst (64 % released, 129 pauses; with the probability gate 27 %).

The probability is the model's own estimate that the sentence ended: the probability of the final token of the
transcription (`logprobs[-1]` of the timestamped `onnx-asr` result). The STT plugin's confidence is 1.0 for every answer
today, so `release_min_confidence` does nothing until the STT server reports it; then the rule uses it as is. Its scale
depends on the language and voice: at 0.85 the English made-up voice keeps 8 % of finished questions, French 90 %, Czech 90 %,
Italian 52 %. A threshold per language, from real turns, is needed; one global number is not safe.

### Noise (en, fr, de, es; the first 20 sentences of each, 80 turns)

| Condition | Rule | Coverage, % | Released at a pause, % |
| --- | --- | --- | --- |
| clean | hub rule | 94.9 [89.9, 98.8] | 35.1 [31.0, 39.2] |
| clean | + prob >= 0.85 | 55.7 [44.9, 66.2] | 4.2 [2.5, 5.9] |
| pink noise 5 dB below speech | hub rule | 94.9 [89.7, 98.8] | 49.6 [44.9, 54.0] |
| pink noise 5 dB below speech | + prob >= 0.85 | 59.5 [48.1, 70.9] | 15.5 [11.9, 19.2] |
| babble 10 dB below speech | hub rule | 93.7 [87.5, 98.7] | 51.9 [47.9, 55.7] |
| babble 10 dB below speech | + prob >= 0.85 | 39.2 [28.7, 49.4] | 14.7 [11.0, 18.4] |

Noise makes the recogniser put full stops on cut sentences more often, and its end-mark probability less reliable: the
probability gate at 0.85 lets 15 % of pauses through under noise against 4 % clean (about 0.7 % of turns), and keeps
fewer of the finished questions in babble (39 %). The figures above for the gate are clean-speech figures.

### Where in the question the pause is (11 languages, clean, the rule)

| Pause | Pauses | Released, the rule, % | Released, + probability >= 0.85, % |
| --- | --- | --- | --- |
| after a comma | 129 | 64 | 27 |
| before a function word (a new phrase starts) | 803 | 43 | 6 |
| inside a phrase | 1833 | 42 | 7 |

### Per turn

Of 63 questions a Mini logged, 3 had a pause of 300 to 600 ms inside; a pause shorter than the words' arrival is not exposed
(the satellite has not been told yet), and one longer than the satellite's window ends the turn as it always did. So a
turn is "released, then the person went on" at most with probability (pause exposure) x (share of pauses released); the
exposure is uncertain (Beta(4, 61) posterior, 3 of 63):

| Rule | Released and then continued, % of turns | Saved over all turns, words back at 350 / 450 ms | Questions released early |
| --- | --- | --- | --- |
| the rule | 2.07 [0.75, 5.67] | 237 / 142 ms | 95 % |
| + probability >= 0.75 | 0.57 [0.21, 1.57] | 197 / 118 ms | 79 % |
| + probability >= 0.85 | 0.37 [0.13, 1.01] | 173 / 104 ms | 69 % |
| + probability >= 0.90 | 0.27 [0.10, 0.75] | 163 / 98 ms | 65 % |

"Saved" is 600 ms minus the quiet at which the satellite acts (the later of the words' arrival and its 300 ms minimum),
times the questions released early. The target of under 0.5 % of turns is met by the point estimate from a probability
of 0.85, not by the text rule alone. It is not a cut: a Thalovant Mini undoes the release when the person speaks again
before its window is over ([thalovant/thalovant-esp32: docs/latency-levers.md], "Recovery").

### Per language

| Language | Clips | Coverage, % | Released at a pause, % | Coverage with prob >= 0.85 | Released at a pause with prob >= 0.85 |
| --- | --- | --- | --- | --- | --- |
| en | 40 | 85 | 30 | 8 | 1 |
| fr | 40 | 98 | 40 | 90 | 6 |
| de | 40 | 88 | 43 | 70 | 7 |
| es | 40 | 100 | 38 | 68 | 3 |
| it | 40 | 92 | 34 | 52 | 5 |
| pt | 40 | 100 | 46 | 78 | 3 |
| nl | 40 | 88 | 47 | 72 | 13 |
| pl | 40 | 98 | 50 | 85 | 7 |
| ru | 40 | 98 | 55 | 78 | 15 |
| cs | 40 | 98 | 43 | 90 | 17 |
| uk | 40 | 100 | 60 | 68 | 13 |
| sv | 40 | 92 | 47 | 75 | 22 |
| da | 40 | 95 | 52 | 68 | 18 |
| et | 40 | 98 | 50 | 85 | 27 |
| sl | 40 | 97 | 48 | 87 | 10 |

Parakeet `v3` covers 25 European languages; the other 13 of the Mini's 28 (az ar ca fa gl he id ja ko th tr vi zh) are not among them, so
what it wrote for ten sentences each says nothing about the rule, and **the rule is untested on them** (not shown). Their lists are written from grammar only. That is why `release_langs` is empty by default,
and then means the eleven languages in the first table (`MEASURED_LANGS`: en fr de es it pt nl pl ru cs uk); sv, da, et and
sl are covered by parakeet but it reads them poorly (its word error rate on this speech is 12 to 91 %), and the rule
releases as often there as elsewhere because it works on the text, right or wrong. `*` follows every language with a rule.

## What needs a satellite and a real voice to prove

- That the satellite's words really arrive about 350 ms after speech ends; the saving is 600 ms minus that.
- The rate at which real people pause after a request that stands alone, which no made-up speech can give. A Thalovant Mini
  logs it with the setting off (`speech again after a pause of N ms: ... the hub's words had come, called complete`), so
  a canary needs `release_on_complete` on the hub and nothing else.
- Per-language thresholds for `release_min_confidence`, which need an STT server that reports the end-of-sentence
  probability.
- Whether the skills tolerate a second run (what a released-then-continued turn costs); an intent gate
  (an intent gate on `early_skill`'s read-only list, a follow-up) makes it harmless for read-only intents.

