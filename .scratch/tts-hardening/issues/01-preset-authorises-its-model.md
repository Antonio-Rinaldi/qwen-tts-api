# 01 — A preset's pinned model authorises itself

**What to build:** A model pinned by a preset is allowed for that provider. The allow-list becomes the union of the
provider's env var (or its default) and every model any preset pins for it.

Two files of operator configuration disagreed and the server chose to die rather than reconcile them. There is no
security boundary here to protect: whoever writes `config/presets.json` is whoever writes `TTS_MLX_AUDIO_MODEL_ALLOWED`.

**Status:** done

- [x] A model pinned by a preset is accepted for that provider without any env var
- [x] The union is per provider — a model pinned for `voxtral` does not become allowed for `mlx_audio`
- [x] An explicit allow-list still applies: pinned models are added to it, never replace it
- [x] A preset that pins no model changes nothing
- [x] The default model stays in the list whatever the presets say
- [x] Startup no longer exits for this reason, and the case that used to exit now boots
- [x] A model that is neither pinned nor allowed is still refused, at request time, as before

## Comments

`Settings.authorise_preset_models` widens the per-provider lists and then re-flattens `tts_model_allowed`, which is
the view the request path reads — without that second step the preset would be authorised and the request that used
it still refused.

The refresh no-ops when there is no active provider, because the preset tests build a partial `Settings` via
`object.__new__` that fills only the slots the preset initializer touches.

**A documented criterion changed.** UAT-PR-12's model half asserted a `SystemExit` when a preset pinned a model the
allow-list did not carry. That is the behaviour this ticket removes, so its test now asserts the new rule and says
why. The provider half is untouched and still exits: an unknown provider has nothing to authorise a model against.
