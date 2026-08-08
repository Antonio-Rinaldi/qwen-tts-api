# 03 — Thread affinity belongs to the backend, not to one provider

**What to build:** Move the MLX thread affinity from `mlx_audio_provider.py` into the layer both MLX providers share,
so a provider declares that its models are thread-bound and the shared code honours it for the load and for the use.

`voxtral_provider.py` loads MLX models the same way and is one `TTS_PRELOAD_MODELS` away from the identical 500. The
existing fix works and is mutation-checked; it is in the wrong place.

**Status:** todo

- [ ] Both MLX-backed providers load and generate on the one MLX thread; the vllm-omni provider is untouched by it
- [ ] The affinity is declared once, as a property of the provider, rather than repeated at each call
- [ ] `LRUModelCache.warm` runs on the startup path — a model warmed there must end up on the MLX thread too, or the
      preload case still breaks
- [ ] An error raised inside the MLX thread reaches the caller unchanged, so provider error handling still works
- [ ] The existing affinity tests still pass and cover the second provider
- [ ] Removing the affinity makes the tests fail with the production error, verbatim
