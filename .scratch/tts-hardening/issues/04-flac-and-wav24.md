# 04 — `flac` and `wav24` are produced, not ignored

**What to build:** The pipeline emits the format that was asked for, with the media type that matches it.

Today a preset may ask for `flac` or `wav24`, the pipeline emits WAV at the model's native rate, and the loss is
reported in `X-Preset-Ignored-Knobs`. The shipped `quality` preset asks for `flac` and returns `audio/wav`.

**Blocked by:** 03 (encoding runs where synthesis runs)

**Status:** done

- [x] One module owns format → bytes → media type; no response site names a content type of its own
- [x] `flac` returns FLAC bytes as `audio/flac`, and the bytes open as FLAC
- [x] `wav24` returns 24 kHz WAV, resampling only when the model's rate differs
- [x] `wav` is byte-identical to today — the sha256 parity gate is the assertion, not a comment
- [x] A request may ask for any of the three; only an unknown format is a 400
- [x] An honoured format no longer appears in `X-Preset-Ignored-Knobs`
- [x] Both `BUGS.md` entries are removed, the second answered in the docs: `sample_rate` is not a preset knob, and
      `wav24` is how a rate is asked for

## Comments

`services/audio_encoding.py` owns the three-way mapping. `wav` returns the very same object rather than an equal
one — the parity gate hashes that path, and re-encoding WAV on the way through would break byte-compatibility for
every existing caller to serve two new ones. `wav24` passes through untouched when the model already runs at 24 kHz,
which every model here does; the resample is polyphase (scipy, already a hard dependency of mlx-audio) so a
downsample filters before decimating instead of folding high frequencies back in.

**A second bug surfaced while wiring it.** A request explicitly asking for `flac` was overridden by the default
preset's `wav`, because the preset had unconditional precedence over `response_format`. It has precedence only over
the schema default now — the one value a request cannot prove it meant. Every other value was typed on purpose, which
is what FR-PR-08 says about explicit fields generally.

Streaming a non-wav format is refused rather than downgraded: a FLAC container is written once at the end and has
nowhere to live in an unframed body.

The soft-ignore machinery stays even though `response_format` was its only user. It is where the next unsupported
knob surfaces, and the test that used to assert the format was ignored now asserts it is delivered.
