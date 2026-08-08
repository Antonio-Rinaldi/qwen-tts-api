# Hardening llm-tts-api

Three things found by running the server against a real client rather than by reading it. Each was survivable — the
server has been in daily use — and each fails in a way that looks like something else.

## What is wrong

**A preset can stop the server booting.** Each preset may pin a provider and a model, and startup checks those against
that provider's allow-list, which defaults to the single default model. A preset naming anything else is a
`SystemExit: config_error.preset_provider_invalid` before the socket binds. Two files of operator configuration
disagree by construction, and the log line names neither the variable that would fix it nor the file that caused it.

**An mlx-audio model may only be used from the thread that loaded it.** From any other:
`RuntimeError: There is no Stream(gpu, 0) in current thread` — measured with mlx 0.31.2 and mlx-audio 0.4.3, for
cloned and named voices alike, and unchanged by `mx.set_default_device` or `mx.set_default_stream` on the calling
thread. Synthesis runs through `anyio.to_thread.run_sync`, and an idle pool hands the same worker back every time, so
a sequential session loads and generates on one thread and works. It breaks when the two land on different workers:
under concurrency, with other pool traffic, or whenever `TTS_PRELOAD_MODELS` loads on the main thread and every
request then arrives on a worker.

**`flac` and `wav24` are accepted and quietly not delivered.** A preset may ask for either; the pipeline emits WAV at
the model's native rate and reports the loss in `X-Preset-Ignored-Knobs`. The shipped `quality` preset asks for
`flac` and returns `audio/wav`. A request asking directly is refused with a 400.

## What it should do instead

- A preset that pins a model **authorises** it. A preset file is operator configuration exactly as the allow-list env
  var is; the allow-list is the union, per provider.
- Thread affinity is a property of the **backend**, declared once and honoured by the layer both MLX providers share
  — not a fix applied to whichever provider was being debugged.
- `flac` and `wav24` are produced, with the media type that matches, and stop being reported as ignored. `wav` comes
  out byte-identical to today.

## Decisions

| # | Decision |
|---|---|
| 1 | Formats are implemented for real rather than rejected more loudly. |
| 2 | A preset's pinned model joins its provider's allow-list. Startup stops failing on the disagreement because there no longer is one. |
| 3 | `balanced` stops pinning a provider and model: its own description says "exact byte-compat with Cycle-1 default behaviour", and a pin is the opposite of that. The failing test already said so. |
| 4 | `soundfile` writes FLAC already (`PCM_16`/`PCM_24`, verified). No new dependency. |
| 5 | `wav24` resamples only when the model's rate differs. Qwen3 emits 24 kHz; resampling 24 → 24 is quality lost for nothing. |

## Testing

Existing seams, extended:

| Seam | Why here |
|---|---|
| `tests/test_presets_config.py`, `test_preset_resolution.py` | already build `Settings` with env overrides; the allow-list union is a resolution rule, and an exit code is a poor place to assert one |
| `tests/test_mlx_thread_affinity.py` | already pins the affinity with a model that records which thread touched it — no Metal, no download. Generalised, not rewritten |
| `tests/test_openai_adapter_parity.py` | the sha256 gate on the default path. It is what keeps the format work from changing `wav` |
| a new encoder seam | format → bytes → media type is a pure function and the one place the mapping should exist |

Live, on a spare port (8000 is the game-manager's metrics port): boot with the operator's own presets file; ask for
each of the three formats; confirm `X-Preset-Ignored-Knobs` no longer lists one; set `TTS_PRELOAD_MODELS` and
synthesise twice.
