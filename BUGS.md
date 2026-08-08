### Bugs

_None open._

### Answered

- **The quality preset asked for FLAC and returned a WAV, labelled `audio/wav`.** The pipeline only ever produced
  WAV; `flac` and `wav24` were accepted, soft-ignored, and the loss reported in `X-Preset-Ignored-Knobs`. All three
  formats are produced now, `services/audio_encoding.py` owns format → bytes → media type, and a format that is
  honoured no longer appears in that header. `wav` is still returned byte-identical, which the adapter parity gate
  pins.

  A second thing surfaced while fixing it: a request explicitly asking for a format was overridden by the default
  preset's `wav`. An explicit request field beats a preset pin now, except for `wav` itself — that is the schema
  default, so it is the one value a request cannot prove it meant.

- **"Check whether the preset's properties are actually applied, e.g. sample rate 24000 with quality."** There is no
  `sample_rate` knob on a preset; the rate a request can ask for is spelled `wav24`, and that is honoured now —
  passing the audio through untouched when the model already runs at 24 kHz, which every model in the tree does, and
  resampling only when one does not.
