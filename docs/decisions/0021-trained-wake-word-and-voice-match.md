# 0021. A trained wake word, voice match, and checks after the wake

Date: 2026-11-29
Status: accepted (supersedes the wake word half of 0015)

## Context

After two weeks of use the user found "hey Arcee" waking by itself all the time: of 71
wakes logged since 9 November about half were false, from their own talk, humming, a
crowd and media (the audit: docs/research/2026-11-29-wake-word.md). The keyword spotter
of 0015 plus the matcher trained on three samples (dynamic time warping on log-mel
frames) could not tell the real ones from the false: they came equally close. And a
false wake became a real request: whatever followed was transcribed and run.

Production assistants put several independent checks in a row: a detector trained on
the phrase, a voice check that it is the owner, stricter rules while media plays, and a
check that what followed was meant for them. The user wanted the same: "when I say hey
RC, then and only then" should Arcee wake; a model of our own, small enough for a
CPU-only laptop at the lowest cost; voice match, for several people if possible; and no
extra calls to Groq (its free tier is limited, so a transcript check of every wake was
ruled out).

## Decision

**1. A trained wake word model, run in numpy.** openWakeWord's design: Google's
speech_embedding network (Apache 2.0) turns each 80 ms into 96 numbers, and a small head
per phrase ("hey_arcee", "arcee_stop"; three dense layers, ~100k weights, 0.4 MB) scores
the last 1.28 s. Both ship in the package (arcee/data/wake, 2.6 MB); nothing is
downloaded. The networks are run with numpy alone, not onnxruntime: the embedding
network is streamed layer by layer (each keeps the rows of time it needs), so a step
costs 2-3 ms of one core, about 3% while someone speaks and nothing in a quiet room
(the VAD gates it). Its output matches openWakeWord's to 1e-7.

The heads were trained by us on Kaggle's free T4 (training/wake): positives said by
thousands of synthetic voices (Piper's LibriTTS-R generator), with reverberation and
background noise; near misses ("hey Archie", "hey Siri", "I see", "RC car"...) and
hours of real speech, music, noise, crowds and humming as negatives. Only data that
allows it was trained on: LibriSpeech, AMI, FLEURS (Hindi and English), MUSAN, and
generated crowds and humming. openWakeWord's own negative features and its validation
set are non-commercial: the validation set is only used to measure. Each head's
threshold is set for at most 0.1 false wakes an hour on held-out speech.

**2. Voice match.** Optional, at first-run setup or in Settings → Voice: a person says
"Hey Arcee" four times; 3D-Speaker's CAM++ (sherpa-onnx, a 30 MB download then) turns
each into a 512-number voiceprint, and their average is kept under their name
(voices.json in the models folder; no audio is kept). Several people can be enrolled.
With voice match on, a wake counts only if the wake word's 1.5 s is close enough to
someone enrolled (cosine 0.40, lower for a person whose samples vary, never under
0.30). On LibriSpeech it told 40 speakers apart with 1.1% equal error rate on 1.5 s
clips, in 34 ms. Its int8 version was rejected (178 ms), as was WeSpeaker's CAM++ (23%
EER on short clips).

**3. Detection rules.** The score must stay over the threshold for the head's patience;
a near miss (over 0.6 of the threshold) lowers it to 0.75 of itself for 3 s, so saying
it again is heard without making it lax (Apple's "second chance"); nothing fires for
2 s after a wake. While any media player is playing (MPRIS) the threshold moves half
way to 1.

**4. After the wake.** What Whisper makes of noise or music ("Thank you.", "you",
"...") and stretches of talk over 45 words are not run, and the reason is shown.

**5. Measuring.** `arcee-cli voice-watch` shows every score live against the thresholds;
`voice-test` scans a recording; `wake-eval` gives false wakes an hour over recordings
of speech (or recall over recordings of the phrase); `wake-log` lists kept wakes. With
"Keep the sound of wakes" on (Settings → Voice, off by default), each wake and refusal
is saved with its scores (up to 200), to measure on the user's own audio.

The keyword spotter, the denoiser, the trained matcher (wake_match) and learning from
wakes are gone; `voice-train` is replaced by `voice-enroll`.

## Consequences

- No model to download for the wake word; the VAD (1 MB) still is. The .deb grows by
  2.6 MB; numpy becomes a direct dependency (it already came with sherpa-onnx's
  users).
- Retraining for the user's own voice is local (amended 2026-12-01): `own_voice.py`
  records sessions (52 lines read aloud, then a few minutes of ordinary talk) and
  `tune.py` trains both heads from them, LibriSpeech test-clean and a Kaggle run's
  made voices, in 8 minutes on a GTX 1650. A full Kaggle run (`dataset.sh`, `push.sh`)
  needs 5-6 hours of T4, most of it downloads; two of them failed late (a dropped
  stream, a held-out clip too long for the scene), so it is kept for a new phrase.
- Voice match cannot stop the enrolled person's own chatter: that is the wake word
  model's job, and the not-a-request check's.
- Revisit: a second, bigger verifier on the wake (as Google and Amazon do), and
  training on the user's kept wakes (on this machine, never uploaded).

Measured (2026-12-01), on the user's own voice (3 recorded sessions: desk, across the
room, a fan on), on the 30% of clips held out from training:

| | Kaggle heads (w1, synthetic voices) | tuned on the user's voice |
|---|---|---|
| "Hey Arcee" heard | 1 of 69 | 29 of 33 |
| "Arcee stop" heard | 18 of 42 | 13 of 13 |
| near misses that woke it | 1 of 42 | 1 of 12 ("Hey, I see you") |
| wakes in the user's talk | 0 in 8.9 min | 0 in 2.7 min |
| wakes in held-out LibriSpeech | | 1 in 1.08 h |

The synthetic voices alone did not carry over to the user's Indian English: w1 scored
about 0.01 on their "Hey Arcee"s whatever the gain. The tuned hey_arcee's score peaks for
one 80 ms step, so it runs with patience 1 at 0.6 (patience 2 at its trained 0.395 heard
the same 29 but woke a sentence late live, on the second chance); arcee_stop's
threshold was raised by hand from 0.22 to 0.6, between the user's stops (0.80 and up)
and their talk (0.34 at most).
