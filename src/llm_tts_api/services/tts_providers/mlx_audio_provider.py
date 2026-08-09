from __future__ import annotations

import inspect
import io
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import numpy as np
import soundfile as sf  # type: ignore[import-untyped]

from llm_tts_api.engine import Device
from llm_tts_api.errors import invalid_request
from llm_tts_api.services.tts_providers.base import SynthesisRequest
from llm_tts_api.services.tts_providers.cached_model_provider import CachedModelProvider
from llm_tts_api.services.tts_providers.voice_args import (
    VoiceArgsSelection,
    build_generation_args,
    select_voice_args,
)


class MLXAudioTTSProvider(CachedModelProvider):
    """Generic mlx-audio provider supporting clone and named-voice synthesis."""

    provider_name = "mlx_audio"
    # mlx-audio models capture per-thread state at load; see the base class.
    models_are_thread_bound = True
    # mlx-audio is built on Apple's MLX runtime (Metal backend). Only Apple
    # Silicon hosts ("mps") can execute it; on CUDA/CPU the underlying load
    # would fail. Declared as a capability per FR-HW-07.
    supports_devices: frozenset[Device] = frozenset({"mps"})

    def _load_model(self, model_name: str) -> Any:
        """Load and return an ``mlx_audio`` TTS model instance."""
        try:
            import mlx_audio.tts.utils as mlx_audio_model  # type: ignore[import-untyped]
        except Exception as exc:  # noqa: BLE001
            raise invalid_request(
                "Provider 'mlx_audio' requires the optional dependency 'mlx-audio'",
                param="provider",
            ) from exc

        try:
            model = mlx_audio_model.load(model_name)
        except Exception as exc:  # noqa: BLE001
            raise invalid_request(
                f"Failed to load mlx_audio model '{model_name}': {exc}",
                param="model",
            ) from exc
        return model

    @staticmethod
    def _signature_params(model: Any) -> set[str]:
        """Inspect supported generate parameters, with safe fallback defaults."""
        try:
            return set(inspect.signature(model.generate).parameters.keys())
        except Exception:  # noqa: BLE001
            return {"text", "voice", "ref_audio", "ref_text"}

    @staticmethod
    def _build_voice_selection(request: SynthesisRequest, params: set[str]) -> VoiceArgsSelection:
        """Choose clone or named voice arguments according to project policy."""
        selection = select_voice_args(
            voice_name=request.voice_name,
            ref_audio_path=request.voice.ref_audio_path,
            ref_text=request.voice.ref_text,
            available_params=params,
            prefer_clone=True,
            require_any=True,
        )
        if selection.primary_args:
            return selection

        raise invalid_request(
            "No usable voice provided: configure ref_audio_path/ref_text or set request voice_name",
            param="voice",
        )

    @staticmethod
    def _generation_args(request: SynthesisRequest, params: set[str]) -> dict[str, Any]:
        """Build provider generation arguments (language/temperature/top_p)."""
        if request.generation is None:
            return {}
        return build_generation_args(
            language=request.generation.language,
            temperature=request.generation.temperature,
            top_p=request.generation.top_p,
            available_params=params,
        )

    def _generate(self, model: Any, args: dict[str, Any]) -> list[bytes]:
        """Generate where this model is allowed to be touched, and encode there.

        The encoding is deliberately inside the bound call: ``result.audio`` is
        an ``mx.array``, so reading it is touching the model's memory and is
        subject to the same thread rule as the generation itself.
        """
        return self._run_bound(lambda: [_encode_wav(r) for r in model.generate(**args)])

    def _stream_generate(self, model: Any, args: dict[str, Any]) -> Iterator[bytes]:
        """The same, handing each decoded piece over as it appears."""
        return self._iterate_bound(lambda: (_encode_wav(r) for r in model.generate(**args)))

    def _plan(self, model: Any, request: SynthesisRequest) -> _Plan:
        """Everything a synthesis needs that does not depend on the chunk."""
        params = self._signature_params(model)
        return _Plan(
            voice=self._build_voice_selection(request, params),
            generation=self._generation_args(request, params),
            params=params,
        )

    @staticmethod
    def _args_for(plan: _Plan, chunk: str, *, streaming_interval: float | None) -> dict[str, Any]:
        args: dict[str, Any] = {"text": chunk, **plan.voice.primary_args, **plan.generation}
        # Only ask for streaming where the model declares it. A backend without
        # incremental decoding still answers the same call, one whole chunk at
        # a time — the coarser grain of the same contract.
        if streaming_interval is not None and "stream" in plan.params:
            args["stream"] = True
            if "streaming_interval" in plan.params:
                args["streaming_interval"] = streaming_interval
        return args

    def synthesize_chunks(self, request: SynthesisRequest) -> list[bytes]:
        """Synthesize all chunks and return WAV payloads."""
        model = self._get_model(request.model_name)

        with self._get_model_lock(request.model_name):
            plan = self._plan(model, request)
            output: list[bytes] = []
            for chunk in request.chunks:
                output.extend(self._run_chunk(model, plan, chunk, streaming_interval=None))
            return output

    def synthesize_chunks_stream(self, request: SynthesisRequest) -> Iterator[bytes]:
        """Yield WAV pieces as the decoder produces them.

        With a model that decodes incrementally this is a piece every
        ``streaming_interval`` seconds of speech, which is what lets a listener
        start before the passage exists. The lock is held for the whole
        iteration, so one synthesis per model at a time, exactly as before —
        and it is released when the generator is closed, which a disconnected
        client causes.
        """
        model = self._get_model(request.model_name)

        with self._get_model_lock(request.model_name):
            plan = self._plan(model, request)
            for chunk in request.chunks:
                yield from self._run_chunk(
                    model, plan, chunk, streaming_interval=request.streaming_interval
                )

    def _run_chunk(
        self,
        model: Any,
        plan: _Plan,
        chunk: str,
        *,
        streaming_interval: float | None,
    ) -> Iterator[bytes]:
        """One chunk's pieces, with the named-voice → clone fallback.

        The fallback can only be taken before anything has been emitted: once a
        piece is on its way to a listener, re-running the chunk with different
        arguments would repeat audio they have already heard.
        """
        args = self._args_for(plan, chunk, streaming_interval=streaming_interval)
        emitted = 0
        try:
            for wav in self._stream_or_batch(model, args, streaming_interval):
                emitted += 1
                yield wav
        except AssertionError as exc:
            if emitted or not (plan.voice.used_named_voice and plan.voice.clone_fallback_args):
                raise invalid_request(str(exc), param="voice") from exc
            fallback = self._args_for(
                _Plan(
                    voice=VoiceArgsSelection(
                        primary_args=plan.voice.clone_fallback_args,
                        used_named_voice=False,
                        clone_fallback_args={},
                    ),
                    generation=plan.generation,
                    params=plan.params,
                ),
                chunk,
                streaming_interval=streaming_interval,
            )
            yield from self._stream_or_batch(model, fallback, streaming_interval)

    def _stream_or_batch(
        self, model: Any, args: dict[str, Any], streaming_interval: float | None
    ) -> Iterator[bytes]:
        if streaming_interval is None:
            return iter(self._generate(model, args))
        return self._stream_generate(model, args)


@dataclass(slots=True, frozen=True)
class _Plan:
    """The per-request setup shared by every chunk of one synthesis."""

    voice: VoiceArgsSelection
    generation: dict[str, Any]
    params: set[str]


def _encode_wav(result: Any) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.asarray(result.audio), int(result.sample_rate), format="WAV")
    return buf.getvalue()
