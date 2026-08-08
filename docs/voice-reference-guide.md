# Reference audio: how to make a voice

A cloned voice is a **reference clip plus its transcript**. Everything about the
result — how it sounds, how stable it is, and how long a request takes — is
decided by that clip. This guide is the rules, and the measurements behind each
of them.

The short version, if you only read one paragraph: **8–12 seconds, mono, 24 kHz,
one speaker, clean, with an exact transcript.** A longer clip is not a better
clip. It is slower and it is worse.

---

## Why length is the whole story

The reference is handed to the model on **every generation call** — once per
chunk, not once per request. So its cost is paid over and over inside a single
long passage.

Measured on Apple Silicon against `Qwen/Qwen3-TTS-12Hz-0.6B-Base`, one sentence
of Italian, one chunk, median of three runs. Only the voice changes:

| voice | reference | audio out | wall | ratio to realtime |
|---|---|---|---|---|
| `nova_chunk_2` | 7.7 s | 3.8 s | **3.7 s** | **0.98×** |
| `nova_chunk_3` | 8.5 s | 3.8 s | 3.9 s | 1.00× |
| `nova_chunk_1` | 10.3 s | 3.7 s | 3.8 s | 1.03× |
| `alloy` | 17.2 s | 3.7 s | 4.3 s | 1.16× |
| `gold` | 89.2 s | 5.1 s | 10.5 s | 2.05× |
| `nova` | 598.0 s | 10.1 s | **63.5 s** | **6.31×** |

Two things to take from that table.

**The cost is roughly 100 ms per second of reference, per chunk.** With a 10-second
clip the model synthesises *faster than realtime*. With a 90-second clip it is
twice realtime. With a ten-minute clip it is six times, and a paragraph becomes a
minute of waiting.

**A long reference also makes the model ramble.** The text was identical in every
row, and the audio produced grew from 3.8 s to 5.1 s to **10.1 s**. That is not
a slower rendering of the same speech; it is the model generating more speech
than the sentence contains. So a long clip costs twice: once in the encode, and
again in the extra audio it provokes.

### What this does to a whole passage

A paragraph of ~57 seconds of narration, chunked two sentences at a time (about
twelve chunks):

| reference | reference overhead | total |
|---|---|---|
| 10 s | ~10 s | ~70 s |
| 89 s | ~107 s | ~165 s |
| 598 s | ~720 s | **~13 minutes** |

### Proved on the same recording

`gold` trimmed to ten seconds — same voice, same speaker, same session, just less
of it — against a 900-character paragraph, the size a consumer really sends:

| reference | chunks | audio out | wall | ratio |
|---|---|---|---|---|
| `gold`, 89 s | 4 | 43.9 s | 66.9 s | 1.52× |
| `gold`, 89 s | 1 | 39.2 s | 41.3 s | 1.05× |
| the same 10 s of it | 4 | 57.0 s | 51.7 s | **0.91×** |
| the same 10 s of it | 1 | 72.8 s | 65.0 s | **0.89×** |

Trimming the reference is what takes synthesis **below realtime**. Nothing was
quantised and no model was changed; ten seconds were selected out of ninety.

Fewer, larger chunks help too — 1.52× to 1.05× for the untrimmed voice — because
the reference cost is paid per chunk. The two levers multiply.

One caveat visible in that table: the audio produced for the *same* paragraph
ranges from 39 s to 73 s. The model's output length is unstable, which is its own
problem and the reason these numbers are ratios rather than absolutes.

Nothing else measured comes close. Sampling temperature, `top_p` and the model
cache were all tested and none of them moves the result more than a few percent.

### The second lever: ask for fewer chunks

Because the reference is re-encoded per chunk, a consumer sending whole paragraphs
should ask for a chunk large enough to hold one. Through `POST /v1/audio/speech`,
which forbids per-request knobs by design (FR-PR-10), the only way to set that is
the preset — so there is one for it:

```bash
TTS_DEFAULT_PRESET=narration
```

Measured on the same 900-character paragraph, through that endpoint:

| voice | `balanced` (2 sentences/chunk) | `narration` (12) |
|---|---|---|
| `alloy`, 17 s reference | 37.5 s · 1.00× | 33.9 s · **0.91×** |
| `gold`, 89 s reference | 63.1 s · 1.59× | 41.4 s · **1.06×** |

The worse the reference, the more this helps — which is the point: it does not fix
a bad reference, it stops multiplying it. Fix the reference as well.

`balanced` deliberately keeps its two sentences: it exists to preserve the Cycle-1
byte-identity invariant (A-PR-1 / NFR-PT-05). Use `fast` only when time-to-first-
sound is what matters, and know that it is the **slowest** of the three in total —
one sentence per chunk pays the reference cost most often.

---

## The rules

### Length: 8–12 seconds

Long enough to carry a voice's timbre and cadence, short enough to encode almost
for free. Ten seconds is the sweet spot in the table above.

If you have a longer recording, that is good — **select** ten seconds from it
rather than using all of it. Pick a stretch where the speaker is talking normally
and continuously: no long pause, no laugh, no sentence trailing off.

### One speaker, nothing else

No music, no second voice, no room tone you can hear, no applause, no phone
compression. The model reproduces the *recording* as much as the voice: a clip
with reverb clones a voice in a room, and a clip with a hum clones the hum.

### Mono, 24 kHz, 16-bit WAV

24 kHz is what the model works at, so anything higher is resampled on the way in
— you pay for the extra data and get nothing. Three of the seed voices are 48 kHz
for that reason and should not be.

Mono, because a stereo clip carries two copies of the same thing.

### Level: loud but not clipped

Peak around −3 dBFS, no samples at full scale. A clipped reference clones the
distortion. A very quiet reference makes the model guess.

### Trim the edges

No silence at the start or end, and no half-breath cut off mid-way. The first and
last moments of the clip carry disproportionate weight.

### The transcript must be exact

`ref_text` is the transcript of *that clip*, word for word, including the false
starts if there are any. Alignment between audio and text is what makes cloning
stable: a transcript that says something the audio does not is worse than a
shorter clip with a correct one.

Punctuate it the way it is spoken. A comma where the speaker pauses helps; a
comma where they do not, hurts.

---

## What the reference decides about the output

Length and cleanliness are measured above. The rest of this section is how
reference-conditioned TTS behaves as a family, and it is worth verifying with
your own ears on your own clips rather than taken on faith:

- **Pace carries over.** A reference read quickly produces quick speech, for every
  passage, forever. If the voice is for a slow, heavy character, record slowly.
- **So does emotional register.** A cheerful clip makes a cheerful narrator. A
  neutral, level reading is the most useful default because it leaves room for the
  text to carry the emotion.
- **So does accent and idiolect** — including regional vowels and habitual filler.
- **Language matters.** A reference in one language synthesising another produces
  an accent. Record the reference in the language the voice will speak, and set
  `language` on the voice record to match.
- **Whispering, shouting and singing clone as themselves.** Useful deliberately,
  a trap accidentally.

What the reference does **not** fix: the model's occasional degenerate generation,
where it loops or over-runs a short text. It was observed once during measurement
even with a good reference. Lowering `temperature` does not prevent it — measured
across 0.8 / 0.6 / 0.4 / 0.2, the audio length was unchanged.

---

## Making one

```bash
# Select ten seconds you like from a longer recording, then clean it.
ffmpeg -y -i input.wav -ss 00:00:12 -t 10 \
  -af "aformat=channel_layouts=mono,highpass=f=80,lowpass=f=8000,afftdn=nf=-23,acompressor=threshold=-21dB:ratio=2.5:attack=4:release=60:makeup=2,silenceremove=start_periods=1:start_silence=0.05:start_threshold=-50dB,areverse,silenceremove=start_periods=1:start_silence=0.05:start_threshold=-50dB,areverse" \
  -ar 24000 -ac 1 -sample_fmt s16 reference.wav
```

What the filters do, in order: force mono; drop rumble below 80 Hz and hiss above
8 kHz; denoise; even out the level; then trim leading and trailing silence (the
`areverse` pair is how you trim the tail with the filter that only trims heads).
`-ar 24000` does the resampling.

There is deliberately no `resampler=soxr` here. It reads well in a recipe and it
fails on any ffmpeg built without `libsoxr` — including Homebrew's, where the whole
command dies with `Conversion failed!` and an empty output file. ffmpeg's built-in
resampler is entirely adequate going from 48 kHz to 24 kHz. Verified: the command
above produces exactly 10.00 s, 24 kHz, 1 channel.

Then check it before you register it:

```bash
ffprobe -v error -show_entries stream=sample_rate,channels,duration \
  -of default=noprint_wrappers=1 reference.wav
ffmpeg -v error -i reference.wav -af astats=measure_overall=Peak_level -f null -
```

Expect `sample_rate=24000`, `channels=1`, a duration between 8 and 12 seconds, and
a peak level below 0 dB. If the duration is 90 seconds, go back and select.

---

## Registering it

```bash
curl -X POST http://localhost:8000/v1/tts/voices \
  -F 'metadata={"id":"ferryman","transcript":"the exact words spoken in the clip","language":"Italian","consent_acknowledged":true,"description":"low, unhurried, a rasp at the edges","tags":["male","old","calm"]};type=application/json' \
  -F 'audio=@reference.wav;type=audio/wav'
```

Fill in `description` and `tags` properly. They are not decoration: a consumer
that has to choose a voice for a character reads them, and an empty description
tells it nothing.

The upload path enforces `TTS_REFAUDIO_MAX_BYTES` (10 MB by default), which a
correctly-made 10-second 24 kHz mono clip comes nowhere near — it is about 480 KB.
**The seed-ingestion path does not enforce it**, which is how references of 34 MB
and 230 MB came to exist in the reference deployment. A seed file is not a reason
to skip this guide.

---

## Auditing what you already have

```bash
python3 - <<'PY'
import glob, os, wave
for path in sorted(glob.glob("var/voices/blobs/*.wav")):
    with wave.open(path) as clip:
        seconds = clip.getnframes() / clip.getframerate()
    verdict = "ok" if 6 <= seconds <= 14 and clip.getframerate() == 24000 else "REVIEW"
    print(f"{os.path.basename(path):20} {seconds:7.1f}s  {clip.getframerate():6d} Hz  "
          f"{clip.getnchannels()} ch  {os.path.getsize(path) / 1e6:6.1f} MB  {verdict}")
PY
```

A voice that comes back `REVIEW` is not broken — it works, it is just paying for
itself on every chunk of every request. Re-selecting ten seconds out of it and
re-registering is the single largest speed improvement available to this service.
