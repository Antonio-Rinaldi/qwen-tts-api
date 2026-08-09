from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

from llm_tts_api.config import VoiceConfig
from llm_tts_api.engine import Device


@dataclass(slots=True, frozen=True)
class GenerationOptions:
    """Provider-agnostic generation tuning values."""

    language: str
    temperature: float
    top_p: float


@dataclass(slots=True, frozen=True)
class SynthesisRequest:
    """Normalized request passed from service layer to a provider strategy."""

    model_name: str
    chunks: list[str]
    voice: VoiceConfig
    voice_name: str = ""
    response_format: str = "wav"
    generation: GenerationOptions | None = None
    #: Seconds of speech a backend should decode before handing a piece over,
    #: when it is being consumed through :meth:`synthesize_chunks_stream`.
    #: Smaller means sound sooner and more decoder calls; larger means the
    #: opposite. Ignored by a backend that cannot decode incrementally.
    streaming_interval: float = 2.0


class TTSProviderStrategy(Protocol):
    """Strategy contract implemented by every TTS provider backend.

    ``supports_devices`` declares the set of inference devices a provider
    can run on. The auto-selection layer (S-006 / FR-HW-04..07) uses this
    capability set to pick a viable provider for the detected device, and
    to validate any explicit ``TTS_PROVIDER`` env override.
    """

    provider_name: str
    supports_devices: frozenset[Device]

    def synthesize_chunks(self, request: SynthesisRequest) -> list[bytes]:
        """Generate one WAV payload per input chunk."""
        ...

    def synthesize_chunks_stream(self, request: SynthesisRequest) -> Iterator[bytes]:
        """Yield WAV payloads as they are decoded, rather than at the end.

        The unit is whatever the backend can decode incrementally — for a model
        that supports it, a piece every ``streaming_interval`` seconds of
        speech; for one that does not, a whole chunk at a time, which is what
        :meth:`synthesize_chunks` already produces.

        Every implementation therefore has a correct answer available without
        new machinery, and the caller does not have to ask which kind it got.
        """
        ...
