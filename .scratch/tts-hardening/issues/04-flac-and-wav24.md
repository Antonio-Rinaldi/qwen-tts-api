# 04 — `flac` and `wav24` are produced, not ignored

**What to build:** The pipeline emits the format that was asked for, with the media type that matches it.

Today a preset may ask for `flac` or `wav24`, the pipeline emits WAV at the model's native rate, and the loss is
reported in `X-Preset-Ignored-Knobs`. The shipped `quality` preset asks for `flac` and returns `audio/wav`.

**Blocked by:** 03 (encoding runs where synthesis runs)

**Status:** todo

- [ ] One module owns format → bytes → media type; no response site names a content type of its own
- [ ] `flac` returns FLAC bytes as `audio/flac`, and the bytes open as FLAC
- [ ] `wav24` returns 24 kHz WAV, resampling only when the model's rate differs
- [ ] `wav` is byte-identical to today — the sha256 parity gate is the assertion, not a comment
- [ ] A request may ask for any of the three; only an unknown format is a 400
- [ ] An honoured format no longer appears in `X-Preset-Ignored-Knobs`
- [ ] Both `BUGS.md` entries are removed, the second answered in the docs: `sample_rate` is not a preset knob, and
      `wav24` is how a rate is asked for
