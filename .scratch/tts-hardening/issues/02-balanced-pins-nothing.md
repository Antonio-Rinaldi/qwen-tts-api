# 02 — `balanced` pins nothing

**What to build:** Remove the `provider` and `model` pins from the `balanced` preset in `config/presets.json`.

`test_hf2_balanced_preset_leaves_provider_and_model_unset` is the only red test on `master` and has been for a while.
It asserts what the preset's own description claims — "Cycle-1 default behaviour", byte-compatible — and a pin is the
opposite: it overrides the global default instead of deferring to it. The test states the intent; the file drifted.

**Blocked by:** 01 (the allow-list union changes what a pin means, so the pins are worth removing after, not before)

**Status:** done

- [x] `balanced` carries no `provider` and no `model`
- [x] The pre-existing failing test passes, unmodified
- [x] `fast` and `quality` keep their pins — only `balanced` claims to be the default
- [x] The byte-parity gate on the default path still passes

## Comments

The sibling guard, `test_hf2_quality_preset_pins_provider_and_model`, asserted a specific model name read out of
`config/presets.json` — a file operators are meant to tune in place. Any tuning turned the suite red, which is how a
guard against drift becomes a guard against use. It now asserts THAT quality pins a provider and a model, which is
the invariant HF-2 actually wanted.

Only the `balanced` hunk is committed. The operator's own edit to `quality` in the same file stays an unstaged
working-tree change, as it was.
