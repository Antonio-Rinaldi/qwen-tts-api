# 03 — Thread affinity belongs to the backend, not to one provider

**What to build:** Move the MLX thread affinity from `mlx_audio_provider.py` into the layer both MLX providers share,
so a provider declares that its models are thread-bound and the shared code honours it for the load and for the use.

`voxtral_provider.py` loads MLX models the same way and is one `TTS_PRELOAD_MODELS` away from the identical 500. The
existing fix works and is mutation-checked; it is in the wrong place.

**Status:** done

- [x] Both MLX-backed providers load and generate on the one MLX thread; the vllm-omni provider is untouched by it
- [x] The affinity is declared once, as a property of the provider, rather than repeated at each call
- [x] `LRUModelCache.warm` runs on the startup path — a model warmed there must end up on the MLX thread too, or the
      preload case still breaks
- [x] An error raised inside the MLX thread reaches the caller unchanged, so provider error handling still works
- [x] The existing affinity tests still pass and cover the second provider
- [x] Removing the affinity makes the tests fail with the production error, verbatim

## Comments

The affinity is a class attribute on `CachedModelProvider` — `models_are_thread_bound` — and the base routes the load
through it in both retrieval paths, the shared LRU and the legacy dict. That covers `LRUModelCache.preload` for free:
it delegates to `get_or_load` with the provider's loader, so a model warmed at startup is warmed on the MLX thread.

`vllm-omni` leaves the flag alone: it talks to a remote server, and pinning that to one thread would serialise its
requests for nothing. The test asserting that a non-bound provider loads where it was called is what keeps someone
from making the affinity universal by accident.

Both providers now generate through a small typed `_generate` helper rather than a lambda at the call site — mypy
cannot infer a lambda with a bound default, and ruff flags one that closes over a loop variable.
