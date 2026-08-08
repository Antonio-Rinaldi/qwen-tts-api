"""A preset that pins a model authorises it.

Two files say which models an operator may use — ``config/presets.json`` and
``TTS_<PROVIDER>_MODEL_ALLOWED`` — and until now they could disagree, at which
point the server exited before binding its socket with a message naming neither
the variable to set nor the file that caused it.

There is no boundary being defended between them: whoever writes the presets
file is whoever writes the env var. So the allow-list is the union, and the
disagreement stops existing rather than being reported better.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llm_tts_api.config import Settings
from llm_tts_api.services.presets.config import (
    PresetProviderInvalidError,
    load_preset_registry,
    models_pinned_by_presets,
    validate_preset_providers,
)
from llm_tts_api.services.presets.startup import initialize_preset_registry

MLX = "mlx_audio"
OTHER_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"


def _write_presets(path: Path, presets: dict[str, object]) -> None:
    path.write_text(json.dumps(presets), encoding="utf-8")
    path.chmod(0o600)


def _preset(**defaults: object) -> dict[str, object]:
    return {"label": "L", "description": "d", "defaults": defaults}


@pytest.fixture
def presets_file(tmp_path: Path) -> Path:
    return tmp_path / "presets.json"


class TestModelsPinnedByPresets:
    """The pure half: which models does this file ask for, per provider."""

    def test_collects_a_pinned_model_under_its_provider(self, presets_file: Path) -> None:
        _write_presets(
            presets_file,
            {"balanced": _preset(provider=MLX, model=OTHER_MODEL)},
        )
        pinned = models_pinned_by_presets(load_preset_registry(presets_file))

        assert pinned == {MLX: frozenset({OTHER_MODEL})}

    def test_keeps_providers_apart(self, presets_file: Path) -> None:
        # A model pinned for voxtral must not become allowed for mlx_audio:
        # the whole point of a per-provider allow-list is that they differ.
        _write_presets(
            presets_file,
            {
                "balanced": _preset(provider=MLX, model="a"),
                "fast": _preset(provider="voxtral", model="b"),
            },
        )
        pinned = models_pinned_by_presets(load_preset_registry(presets_file))

        assert pinned == {MLX: frozenset({"a"}), "voxtral": frozenset({"b"})}

    def test_ignores_a_preset_that_pins_no_model(self, presets_file: Path) -> None:
        _write_presets(presets_file, {"balanced": _preset(provider=MLX)})

        assert models_pinned_by_presets(load_preset_registry(presets_file)) == {}

    def test_ignores_a_model_pinned_without_a_provider(self, presets_file: Path) -> None:
        # Which provider would it authorise? An auto-selected provider may pick
        # a different one at runtime, so this stays a runtime question.
        _write_presets(presets_file, {"balanced": _preset(model=OTHER_MODEL)})

        assert models_pinned_by_presets(load_preset_registry(presets_file)) == {}

    def test_gathers_several_presets_onto_one_provider(self, presets_file: Path) -> None:
        _write_presets(
            presets_file,
            {
                "fast": _preset(provider=MLX, model="a"),
                "balanced": _preset(provider=MLX, model="b"),
                "quality": _preset(provider=MLX, model="a"),
            },
        )
        pinned = models_pinned_by_presets(load_preset_registry(presets_file))

        assert pinned == {MLX: frozenset({"a", "b"})}


class TestAuthorisingThemOnSettings:
    def test_a_pinned_model_becomes_allowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TTS_MLX_AUDIO_MODEL_ALLOWED", raising=False)
        settings = Settings()
        assert OTHER_MODEL not in settings.tts_mlx_audio_model_allowed

        settings.authorise_preset_models({MLX: frozenset({OTHER_MODEL})})

        assert OTHER_MODEL in settings.tts_mlx_audio_model_allowed

    def test_an_explicit_allow_list_is_added_to_and_not_replaced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TTS_MLX_AUDIO_MODEL_ALLOWED", "explicitly-allowed")
        settings = Settings()

        settings.authorise_preset_models({MLX: frozenset({OTHER_MODEL})})

        assert "explicitly-allowed" in settings.tts_mlx_audio_model_allowed
        assert OTHER_MODEL in settings.tts_mlx_audio_model_allowed

    def test_the_default_model_survives(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TTS_MLX_AUDIO_MODEL_ALLOWED", raising=False)
        settings = Settings()
        default = settings.tts_mlx_audio_model_default

        settings.authorise_preset_models({MLX: frozenset({OTHER_MODEL})})

        assert default in settings.tts_mlx_audio_model_allowed

    def test_the_active_provider_view_is_refreshed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `tts_model_allowed` is the flattened view the request path reads; a
        # widening it did not see would authorise the preset and still refuse
        # the request that used it.
        monkeypatch.setenv("TTS_PROVIDER", MLX)
        settings = Settings()

        settings.authorise_preset_models({MLX: frozenset({OTHER_MODEL})})

        assert OTHER_MODEL in settings.tts_model_allowed

    def test_a_provider_nobody_pinned_is_untouched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = Settings()
        before = list(settings.tts_voxtral_model_allowed)

        settings.authorise_preset_models({MLX: frozenset({OTHER_MODEL})})

        assert settings.tts_voxtral_model_allowed == before

    def test_an_unknown_provider_name_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Validation reports an unknown provider properly; this must not fall
        # over first, and must not invent a slot for it.
        settings = Settings()

        settings.authorise_preset_models({"not-a-provider": frozenset({"x"})})

        assert not hasattr(settings, "tts_not_a_provider_model_allowed")


class TestStartup:
    def test_a_preset_pinning_an_unlisted_model_no_longer_kills_startup(
        self, presets_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The reported case: quality pinned to the 1.7B model, no env var set.
        _write_presets(
            presets_file,
            {
                "balanced": _preset(),
                "quality": _preset(provider=MLX, model=OTHER_MODEL),
            },
        )
        monkeypatch.delenv("TTS_MLX_AUDIO_MODEL_ALLOWED", raising=False)
        monkeypatch.setenv("TTS_PRESETS_FILE", str(presets_file))
        monkeypatch.setenv("TTS_DEFAULT_PRESET", "balanced")
        settings = Settings()

        registry = initialize_preset_registry(settings)

        assert "quality" in registry.names()
        assert OTHER_MODEL in settings.tts_mlx_audio_model_allowed

    def test_an_unknown_provider_still_stops_startup(
        self, presets_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Widening the model list must not turn a nonexistent provider into a
        # silent success: there is nothing to authorise it against.
        _write_presets(
            presets_file,
            {"balanced": _preset(provider="nope", model="x")},
        )
        monkeypatch.setenv("TTS_PRESETS_FILE", str(presets_file))
        monkeypatch.setenv("TTS_DEFAULT_PRESET", "balanced")
        settings = Settings()

        with pytest.raises(PresetProviderInvalidError):
            initialize_preset_registry(settings)

    def test_validation_still_rejects_an_unauthorised_model(
        self, presets_file: Path
    ) -> None:
        # The cross-check itself is unchanged; it is the list handed to it that
        # grew. Called directly with a narrow list, it still refuses.
        _write_presets(presets_file, {"balanced": _preset(provider=MLX, model=OTHER_MODEL)})
        registry = load_preset_registry(presets_file)

        with pytest.raises(PresetProviderInvalidError):
            validate_preset_providers(registry, {MLX: frozenset({"something-else"})})
