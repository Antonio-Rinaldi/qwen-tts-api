"""Shared service-layer entry point for rich + OpenAI-adapter synthesis (S-017).

The rich endpoint ``POST /v1/tts/synthesize`` and the OpenAI-adapter
``POST /v1/audio/speech`` both funnel through :func:`synthesize_core` so
there is exactly one synthesis pipeline (BR-9). The router handlers stay
thin: they resolve their FastAPI ``Depends`` graph and pass it as plain
arguments. No HTTP indirection between the two handlers.

The audio-adapter router (:mod:`llm_tts_api.routers.audio`) imports
:func:`synthesize_core` only — never :class:`SpeechSynthesizer` or
:mod:`llm_tts_api.routers.synthesize`. UAT-OA-03 (a static check in
``tests/test_openai_adapter.py``) pins that constraint.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import tempfile
import wave
from collections.abc import AsyncIterator, Iterator, Mapping, MutableMapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Final, TypeVar, cast

import anyio.to_thread
from fastapi import Request, Response
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from llm_tts_api.config import Settings, VoiceConfig
from llm_tts_api.engine import DeviceProfile
from llm_tts_api.errors import (
    OpenAIError,
    OpenAIHTTPException,
    capacity_error,
    internal_error,
    invalid_request,
    voice_error,
)
from llm_tts_api.observability import current_request_id
from llm_tts_api.schemas.synthesis import SynthesizeRequest
from llm_tts_api.services.audio_encoding import (
    SUPPORTED_FORMATS,
    encode_audio,
    media_type_for,
)
from llm_tts_api.services.audio_postprocessing import (
    normalize_wav_rms,
    soften_tail,
    tail_was_cut,
)
from llm_tts_api.services.presets.config import PresetPostprocess, PresetRegistry
from llm_tts_api.services.text_preprocessing import (
    preprocess_for_tts,
    split_text_semantic,
)
from llm_tts_api.services.tts_providers.auto_select import ProviderSelection
from llm_tts_api.services.tts_providers.base import (
    GenerationOptions,
    SynthesisRequest,
    TTSProviderStrategy,
)
from llm_tts_api.services.tts_providers.registry import TTSProviderRegistry
from llm_tts_api.services.tts_service import _concat_wav_bytes
from llm_tts_api.services.voice_store import (
    VoiceBlobRepository,
    VoiceIdInvalidError,
    VoiceMetadataRepository,
    VoiceNotFoundError,
    VoiceRecord,
)

logger = logging.getLogger(__name__)


_T = TypeVar("_T")


# Every format the encoder can produce. A preset asking for one of these is
# honoured, so it must not be reported in ``X-Preset-Ignored-Knobs`` — a knob
# listed as ignored while being obeyed is worse than either alone.
_PIPELINE_SUPPORTED_FORMATS: Final[frozenset[str]] = frozenset(SUPPORTED_FORMATS)

#: The schema default. A request carrying this cannot prove it was deliberate.
_DEFAULT_RESPONSE_FORMAT: Final[str] = "wav"

#: Seconds of speech per streamed piece when neither request nor preset says.
#: Two is the model's own default and measured well: pieces arrive every ~1.75 s
#: of wall time for 2 s of speech, so a listener started on the first one never
#: catches up.
_DEFAULT_STREAMING_INTERVAL: Final[float] = 2.0


@dataclass(frozen=True, slots=True)
class EffectiveSynthesisConfig:
    """Frozen, fully-resolved synthesis configuration (S-028 / FR-PR-06).

    Single shape consumed downstream by all synthesis code. Built by
    :func:`resolve_preset` from a request + a request-scoped
    :class:`PresetRegistry` snapshot + :class:`Settings`. ``ignored_knobs``
    captures preset-supplied values the active pipeline cannot honor
    (BR-17). ``effective_overrides`` records explicit request fields that
    overrode preset pins (FR-PR-08) — surfaced verbatim in the
    ``X-Preset-Effective`` response header.
    """

    preset_name: str
    provider: str | None
    model: str | None
    temperature: float | None
    top_p: float | None
    max_sentences_per_chunk: int | None
    streaming_interval: float | None
    normalize_db: float | None
    response_format: str
    postprocess: PresetPostprocess | None
    language: str | None = None
    number_lang: str | None = None
    voice: str | None = None
    ignored_knobs: tuple[str, ...] = ()
    effective_overrides: Mapping[str, str] = field(default_factory=dict)


def _format_value(value: object) -> str:
    """Render a resolved field value for the ``X-Preset-Effective`` header."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _format_preset_effective_header(cfg: EffectiveSynthesisConfig) -> str:
    """Format ``X-Preset-Effective: <name>(field=value,...)`` per FR-PR-08.

    Lists the resolved effective config in a deterministic, key-sorted
    order so operators see a stable shape across requests.
    """
    parts: list[tuple[str, object]] = []
    if cfg.provider is not None:
        parts.append(("provider", cfg.provider))
    if cfg.model is not None:
        parts.append(("model", cfg.model))
    if cfg.temperature is not None:
        parts.append(("temperature", cfg.temperature))
    if cfg.top_p is not None:
        parts.append(("top_p", cfg.top_p))
    if cfg.max_sentences_per_chunk is not None:
        parts.append(("max_sentences_per_chunk", cfg.max_sentences_per_chunk))
    if cfg.streaming_interval is not None:
        parts.append(("streaming_interval", cfg.streaming_interval))
    if cfg.normalize_db is not None:
        parts.append(("normalize_db", cfg.normalize_db))
    if cfg.language is not None:
        parts.append(("language", cfg.language))
    if cfg.number_lang is not None:
        parts.append(("number_lang", cfg.number_lang))
    if cfg.voice is not None:
        parts.append(("voice", cfg.voice))
    parts.append(("response_format", cfg.response_format))
    body = ",".join(f"{k}={_format_value(v)}" for k, v in sorted(parts, key=lambda kv: kv[0]))
    return f"{cfg.preset_name}({body})"


def resolve_preset(
    request: SynthesizeRequest,
    snapshot: PresetRegistry,
    settings: Settings,
) -> EffectiveSynthesisConfig:
    """Resolve preset + request overrides into a frozen synthesis config (S-028 T3).

    Pure: reads only the three explicit arguments — never ``app.state``.
    The ``snapshot`` is captured at request-start by the caller (S-029
    request-scoped semantic per NFR-PR-04). Precedence is per BR-10:

        explicit request field > preset defaults > Settings/VoiceRecord defaults

    Unknown preset name raises ``validation_error.preset_unknown`` (FR-PR-07).
    Conflicts between explicit fields and preset pins are recorded in
    ``effective_overrides`` and logged at WARN (FR-PR-08). Knobs the
    active pipeline cannot honor are appended to ``ignored_knobs`` (BR-17 /
    FR-PR-09).
    """
    name = request.preset if request.preset is not None else settings.tts_default_preset
    entry = snapshot.get(name)
    if entry is None:
        available = sorted(snapshot.names())
        raise OpenAIHTTPException(
            status_code=400,
            error=OpenAIError(
                message=(f"unknown preset {name!r}; available presets: {available}"),
                type="validation_error",
                code="preset_unknown",
                param="preset",
            ),
        )

    defaults = entry.defaults
    overrides: dict[str, str] = {}
    ignored: list[str] = []
    request_id = current_request_id()

    def _pick(field_name: str, explicit: _T | None, preset_value: _T | None) -> _T | None:
        if explicit is not None and preset_value is not None and explicit != preset_value:
            logger.warning(
                "preset override | request_id=%s preset=%s field=%s explicit=%r preset=%r",
                request_id,
                name,
                field_name,
                explicit,
                preset_value,
            )
            overrides[field_name] = _format_value(explicit)
            return explicit
        if explicit is not None:
            return explicit
        return preset_value

    provider = _pick("provider", request.provider, defaults.provider)
    model = _pick("model", request.model, defaults.model)
    temperature = _pick("temperature", request.temperature, defaults.temperature)
    top_p = _pick("top_p", request.top_p, defaults.top_p)
    streaming_interval = _pick(
        "streaming_interval",
        request.streaming_interval,
        defaults.streaming_interval,
    )
    max_sentences_per_chunk = _pick(
        "max_sentences_per_chunk",
        request.max_sentences_per_chunk,
        defaults.max_sentences_per_chunk,
    )
    normalize_db = _pick("normalize_db", request.normalize_db, defaults.normalize_db)
    language = _pick("language", request.language, defaults.language)
    number_lang = _pick("number_lang", request.number_lang, defaults.number_lang)
    voice = _pick("voice", request.voice, defaults.voice)

    # An explicit request field beats a preset pin (FR-PR-08). ``wav`` is the
    # schema default, so it is the one value a request cannot prove it meant —
    # there the preset wins. Any other value was typed on purpose.
    if request.response_format != _DEFAULT_RESPONSE_FORMAT:
        resolved_format = _pick(
            "response_format", request.response_format, defaults.response_format
        ) or request.response_format
    else:
        resolved_format = defaults.response_format or request.response_format
    if resolved_format not in _PIPELINE_SUPPORTED_FORMATS:
        ignored.append("response_format")

    return EffectiveSynthesisConfig(
        preset_name=name,
        provider=provider,
        model=model,
        temperature=temperature,
        top_p=top_p,
        max_sentences_per_chunk=max_sentences_per_chunk,
        streaming_interval=streaming_interval,
        normalize_db=normalize_db,
        response_format=resolved_format,
        postprocess=defaults.postprocess,
        language=language,
        number_lang=number_lang,
        voice=voice,
        ignored_knobs=tuple(ignored),
        effective_overrides=overrides,
    )


def _build_synthesis_request(
    *,
    model_name: str,
    chunk_text: str,
    voice: VoiceConfig,
    voice_name: str,
    response_format: str,
    streaming_interval: float = 2.0,
) -> SynthesisRequest:
    """Construct one per-chunk :class:`SynthesisRequest` (consolidates two call sites)."""
    return SynthesisRequest(
        model_name=model_name,
        chunks=[chunk_text],
        voice=voice,
        voice_name=voice_name,
        response_format=response_format,
        generation=GenerationOptions(
            language=voice.language,
            temperature=voice.temperature,
            top_p=voice.top_p,
        ),
        streaming_interval=streaming_interval,
    )


def _account(piece: bytes, totals: dict[str, int]) -> bytes:
    """Count a piece on its way out, so the trailers describe what was sent."""
    totals["chunks"] += 1
    totals["duration_ms"] += _wav_duration_ms(piece)
    return piece


_EXHAUSTED = object()


async def _drain_in_thread(iterator: Iterator[bytes]) -> AsyncIterator[bytes]:
    """Pull a synchronous iterator without blocking the event loop.

    One ``next()`` per hop into a worker thread: each step is a model decoding
    audio, so it cannot run here. The iterator is closed on every exit —
    including the caller going away mid-passage, which is what releases the
    backend's model lock and frees its generation thread.
    """
    try:
        while True:
            piece = await anyio.to_thread.run_sync(next, iterator, _EXHAUSTED)
            if piece is _EXHAUSTED:
                return
            yield cast(bytes, piece)
    finally:
        # Only a generator can be closed, and a backend that cannot decode
        # incrementally hands back a plain iterator over a finished list —
        # nothing to release there.
        close = getattr(iterator, "close", None)
        if callable(close):
            await anyio.to_thread.run_sync(close)


def _synthesis_headers(
    *,
    provider_name: str,
    model_name: str,
    device_profile: DeviceProfile,
    record: VoiceRecord,
    chunks: int | None = None,
    duration_ms: int | None = None,
) -> dict[str, str]:
    """FR-EP-04 response headers; ``chunks`` / ``duration_ms`` omitted on the stream path."""
    headers: dict[str, str] = {
        "X-Request-ID": current_request_id(),
        "X-Provider": provider_name,
        "X-Model": model_name,
        "X-Device": device_profile.device,
        "X-Dtype": device_profile.dtype,
        "X-Voice-Source": str(record.source),
        "X-Voice-Id": record.id,
    }
    if chunks is not None:
        headers["X-Chunks"] = str(chunks)
    if duration_ms is not None:
        headers["X-Total-Duration-Ms"] = str(duration_ms)
    return headers


def _wav_duration_ms(wav_bytes: bytes) -> int:
    """Return WAV duration in milliseconds, or 0 if the payload is empty/invalid."""
    if not wav_bytes:
        return 0
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            frames = reader.getnframes()
            rate = reader.getframerate()
            if rate <= 0:
                return 0
            return int(round((frames / rate) * 1000))
    except wave.Error:
        return 0


def _resolve_provider_and_model(
    payload: SynthesizeRequest,
    settings: Settings,
    provider_registry: TTSProviderRegistry,
    provider_selection: ProviderSelection,
    effective: EffectiveSynthesisConfig,
) -> tuple[str, str, TTSProviderStrategy]:
    """Pick provider + model from effective preset+request or auto-selection."""
    provider_name = (effective.provider or "").strip() or provider_selection.provider_name
    provider_strategy = provider_registry.get(provider_name)

    model_name = (effective.model or "").strip() or settings.tts_model_default_for_provider(
        provider_name
    )
    allowed_models = settings.tts_model_allowed_for_provider(provider_name)
    if allowed_models and model_name not in allowed_models:
        raise invalid_request(
            f"model {model_name!r} is not allowed for provider {provider_name!r}",
            param="model",
            code="unknown_model",
        )
    return provider_name, model_name, provider_strategy


def _build_voice_config(
    record: VoiceRecord,
    payload: SynthesizeRequest,
    tmp_path: str,
    effective: EffectiveSynthesisConfig,
) -> VoiceConfig:
    """Merge effective preset+request overrides on top of the stored voice record."""
    language = (effective.language or record.language).strip() or record.language
    number_lang = effective.number_lang if effective.number_lang is not None else record.number_lang
    temperature = effective.temperature if effective.temperature is not None else record.temperature
    top_p = effective.top_p if effective.top_p is not None else record.top_p
    target_db = effective.normalize_db if effective.normalize_db is not None else record.target_db
    max_sentences = (
        effective.max_sentences_per_chunk
        if effective.max_sentences_per_chunk is not None
        else record.max_sentences_per_chunk
    )
    return VoiceConfig(
        ref_audio_path=tmp_path,
        ref_text=record.transcript,
        language=language,
        number_lang=number_lang,
        temperature=temperature,
        top_p=top_p,
        target_db=target_db,
        max_sentences_per_chunk=max_sentences,
    )


def _client_advertises_trailers(request: Request) -> bool:
    """RFC 9110 §10.1.4 TE header parsing — does the client accept trailers?"""
    te_header = request.headers.get("te", "")
    if not te_header:
        return False
    tokens = [t.strip().split(";", 1)[0].lower() for t in te_header.split(",")]
    return "trailers" in tokens


class _TrailerStreamingResponse(StreamingResponse):
    """Streaming WAV response with optional end-of-stream trailers (S-015)."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        headers: Mapping[str, str],
        totals: dict[str, int],
        te_trailers: bool,
    ) -> None:
        super().__init__(
            content=content, status_code=200, headers=dict(headers), media_type="audio/wav"
        )
        self._totals = totals
        self._te_trailers = te_trailers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        extensions = scope.get("extensions") or {}
        supports_trailers = self._te_trailers and "http.response.trailers" in extensions

        async def _send_with_trailer_flag(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start" and supports_trailers:
                message["trailers"] = True
            await send(message)

        await super().__call__(scope, receive, _send_with_trailer_flag)

        if supports_trailers:
            await send(
                {
                    "type": "http.response.trailers",
                    "headers": [
                        (b"x-chunks", str(self._totals.get("chunks", 0)).encode()),
                        (
                            b"x-total-duration-ms",
                            str(self._totals.get("duration_ms", 0)).encode(),
                        ),
                    ],
                    "more_trailers": False,
                }
            )


async def _stream_synthesis_chunks(
    *,
    provider_strategy: TTSProviderStrategy,
    provider_name: str,
    model_name: str,
    chunks: list[str],
    voice: VoiceConfig,
    voice_name: str,
    response_format: str,
    target_db: float,
    concur_sem: asyncio.Semaphore,
    queue_sem: asyncio.Semaphore,
    model_locks: dict[tuple[str, str], asyncio.Lock],
    tmp_path: str,
    totals: dict[str, int],
    streaming_interval: float = 2.0,
) -> AsyncIterator[bytes]:
    """Yield WAV pieces as the backend decodes them.

    The unit used to be a text chunk: each one was synthesised to completion
    before anything went out, so a passage the chunker did not split — which is
    what a large ``max_sentences_per_chunk`` produces — arrived as a single
    piece at the very end. A backend that decodes incrementally now hands over
    a piece every ``streaming_interval`` seconds of speech instead, and one
    that cannot still answers whole chunks. Neither the caller nor the wire
    format can tell which it got: both are WAVs, in order.
    """
    try:
        async with concur_sem:
            key = (provider_name, model_name)
            lock = model_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                model_locks[key] = lock
            async with lock:
                for chunk_text in chunks:
                    synthesis_req = _build_synthesis_request(
                        model_name=model_name,
                        chunk_text=chunk_text,
                        voice=voice,
                        voice_name=voice_name,
                        response_format=response_format,
                        streaming_interval=streaming_interval,
                    )
                    # Off the event loop, not just the iteration: a backend
                    # that cannot decode incrementally does the whole synthesis
                    # inside this call and returns an iterator over the result.
                    pieces = await anyio.to_thread.run_sync(
                        provider_strategy.synthesize_chunks_stream, synthesis_req
                    )
                    # One piece is held back so the last one can be recognised:
                    # only the end of a CHUNK says anything about whether the
                    # generation finished. Every earlier piece ends mid-waveform
                    # by construction — it is an arbitrary two-second slice.
                    held: bytes | None = None
                    async for piece in _drain_in_thread(pieces):
                        if held is not None:
                            yield _account(normalize_wav_rms(held, target_db), totals)
                        held = piece
                    if held is not None:
                        last = normalize_wav_rms(held, target_db)
                        if tail_was_cut(last):
                            logger.warning(
                                "generation stopped mid-waveform | request_id=%s voice=%s",
                                current_request_id(),
                                voice_name,
                            )
                            last = soften_tail(last)
                        yield _account(last, totals)
    finally:
        queue_sem.release()
        with suppress(OSError):
            os.remove(tmp_path)


async def _resolve_voice(
    voice_id: str,
    metadata_repo: VoiceMetadataRepository,
    blob_repo: VoiceBlobRepository,
) -> tuple[VoiceRecord, bytes]:
    """Read the metadata record + blob bytes, mapping repo errors to envelopes."""
    try:
        record = await metadata_repo.get(voice_id)
    except VoiceNotFoundError as exc:
        raise voice_error(
            "voice_not_found",
            f"voice {voice_id!r} not found in voice store",
            status_code=404,
            param="voice",
        ) from exc
    except VoiceIdInvalidError as exc:
        raise invalid_request(str(exc), param="voice") from exc

    try:
        blob_bytes = await blob_repo.get(voice_id)
    except VoiceNotFoundError as exc:
        raise voice_error(
            "voice_blob_missing",
            f"voice {voice_id!r} metadata exists but blob is missing",
            status_code=422,
            param="voice",
        ) from exc
    return record, blob_bytes


async def _run_synthesis(
    *,
    request: Request,
    provider_strategy: TTSProviderStrategy,
    provider_name: str,
    model_name: str,
    chunks: list[str],
    voice: VoiceConfig,
    voice_name: str,
    response_format: str,
) -> list[bytes]:
    """Acquire admission/concurrency/model-lock and run the sync provider."""
    queue_sem: asyncio.Semaphore = request.app.state.queue_semaphore
    concur_sem: asyncio.Semaphore = request.app.state.concurrency_semaphore
    model_locks: dict[tuple[str, str], asyncio.Lock] = request.app.state.model_locks

    if queue_sem.locked():
        raise capacity_error("queue_full", "Server is at capacity; queue is full")
    await queue_sem.acquire()
    try:
        async with concur_sem:
            key = (provider_name, model_name)
            lock = model_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                model_locks[key] = lock
            async with lock:
                outputs: list[bytes] = []
                for index, chunk_text in enumerate(chunks):
                    if await request.is_disconnected():
                        logger.info(
                            (
                                "synthesize cancelled by client disconnect | "
                                "provider=%s model=%s voice=%s chunks_done=%d/%d"
                            ),
                            provider_name,
                            model_name,
                            voice_name,
                            index,
                            len(chunks),
                        )
                        raise asyncio.CancelledError("client disconnected")
                    synthesis_req = _build_synthesis_request(
                        model_name=model_name,
                        chunk_text=chunk_text,
                        voice=voice,
                        voice_name=voice_name,
                        response_format=response_format,
                    )
                    chunk_results = await anyio.to_thread.run_sync(
                        provider_strategy.synthesize_chunks, synthesis_req
                    )
                    outputs.extend(chunk_results)
                return outputs
    finally:
        queue_sem.release()


async def synthesize_core(
    payload: SynthesizeRequest,
    *,
    request: Request,
    settings: Settings,
    provider_registry: TTSProviderRegistry,
    provider_selection: ProviderSelection,
    device_profile: DeviceProfile,
    metadata_repo: VoiceMetadataRepository,
    blob_repo: VoiceBlobRepository,
    preset_snapshot: PresetRegistry,
) -> Response:
    """Shared synthesis entry point (S-017).

    Identical pipeline for both ``POST /v1/tts/synthesize`` (rich endpoint)
    and ``POST /v1/audio/speech`` (OpenAI adapter). Returns a buffered
    :class:`Response` when ``payload.stream`` is False, otherwise a
    :class:`_TrailerStreamingResponse`. Rich-endpoint metadata headers
    (FR-EP-04 inventory) are always populated; the OpenAI adapter strips
    them at the boundary to keep its response shape OpenAI-identical.
    """
    # S-028 / S-029 — the PresetRegistry snapshot is captured at request
    # entry by ``Depends(get_preset_registry_snapshot)`` and passed in
    # explicitly. The resolver is pure and never re-reads
    # ``app.state.preset_registry``, so a mid-flight hot-reload swap
    # (NFR-PR-04) cannot tear this resolution.
    effective = resolve_preset(payload, preset_snapshot, settings)

    # HF-2 / FR-PR-03 — voice may be supplied by the preset, so resolve
    # the preset first and fall back to ``effective.voice`` before
    # raising ``voice_required``.
    resolved_voice = (payload.voice or effective.voice or "").strip()
    if not resolved_voice:
        raise invalid_request("voice is required", param="voice", code="voice_required")
    voice_id = resolved_voice
    preset_headers: dict[str, str] = {
        "X-Preset-Effective": _format_preset_effective_header(effective),
    }
    if effective.ignored_knobs:
        preset_headers["X-Preset-Ignored-Knobs"] = ",".join(effective.ignored_knobs)

    input_text = payload.input
    if not input_text or not input_text.strip():
        raise invalid_request("input is required", param="input")
    if len(input_text) > settings.tts_max_input_chars:
        raise invalid_request(
            (
                f"input length {len(input_text)} exceeds "
                f"TTS_MAX_INPUT_CHARS={settings.tts_max_input_chars}"
            ),
            param="input",
            code="input_too_long",
        )

    record, blob_bytes = await _resolve_voice(voice_id, metadata_repo, blob_repo)

    provider_name, model_name, provider_strategy = _resolve_provider_and_model(
        payload, settings, provider_registry, provider_selection, effective
    )

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f"voice-{voice_id}-", suffix=".wav", delete=False
        ) as tmpf:
            tmpf.write(blob_bytes)
            tmp_path = tmpf.name

        voice_config = _build_voice_config(record, payload, tmp_path, effective)

        normalized_input = preprocess_for_tts(
            input_text, voice_config.number_lang or voice_config.language
        )
        chunks = split_text_semantic(
            normalized_input,
            max_chars=settings.tts_max_input_chars,
            max_sentences_per_chunk=voice_config.max_sentences_per_chunk,
        )
        if not chunks:
            raise invalid_request("input is required", param="input")

        if payload.stream and effective.response_format != "wav":
            # The stream emits WAV frames as they are synthesised; a container
            # that is written once at the end, like FLAC, has nowhere to go in
            # an unframed body. Refused rather than silently downgraded.
            raise invalid_request(
                f"response_format {effective.response_format!r} cannot be streamed; "
                "request stream=false or response_format='wav'",
                param="response_format",
            )

        if payload.stream:
            queue_sem: asyncio.Semaphore = request.app.state.queue_semaphore
            if queue_sem.locked():
                raise capacity_error("queue_full", "Server is at capacity; queue is full")
            await queue_sem.acquire()
            owned_tmp_path = tmp_path
            tmp_path = None
            totals: dict[str, int] = {"chunks": 0, "duration_ms": 0}
            stream_headers = _synthesis_headers(
                provider_name=provider_name,
                model_name=model_name,
                device_profile=device_profile,
                record=record,
            )
            stream_headers.update(preset_headers)
            generator = _stream_synthesis_chunks(
                provider_strategy=provider_strategy,
                provider_name=provider_name,
                model_name=model_name,
                chunks=chunks,
                voice=voice_config,
                voice_name=voice_id,
                response_format=payload.response_format,
                target_db=voice_config.target_db,
                concur_sem=request.app.state.concurrency_semaphore,
                queue_sem=queue_sem,
                model_locks=request.app.state.model_locks,
                tmp_path=owned_tmp_path,
                totals=totals,
                streaming_interval=(
                    effective.streaming_interval
                    if effective.streaming_interval is not None
                    else _DEFAULT_STREAMING_INTERVAL
                ),
            )
            return _TrailerStreamingResponse(
                generator,
                headers=stream_headers,
                totals=totals,
                te_trailers=_client_advertises_trailers(request),
            )

        chunk_wavs = await _run_synthesis(
            request=request,
            provider_strategy=provider_strategy,
            provider_name=provider_name,
            model_name=model_name,
            chunks=chunks,
            voice=voice_config,
            voice_name=voice_id,
            response_format=payload.response_format,
        )

        normalized_chunks = [
            normalize_wav_rms(chunk_wav, target_db=voice_config.target_db)
            for chunk_wav in chunk_wavs
        ]
        # Only the very end of the passage says anything about whether the
        # generation finished; a chunk boundary in the middle is a place the
        # text was split, not a place the model stopped.
        if normalized_chunks and tail_was_cut(normalized_chunks[-1]):
            logger.warning(
                "generation stopped mid-waveform | request_id=%s voice=%s",
                current_request_id(),
                voice_id,
            )
            normalized_chunks[-1] = soften_tail(normalized_chunks[-1])
        merged = _concat_wav_bytes(normalized_chunks)
        duration_ms = _wav_duration_ms(merged)

        headers = _synthesis_headers(
            provider_name=provider_name,
            model_name=model_name,
            device_profile=device_profile,
            record=record,
            chunks=len(chunk_wavs),
            duration_ms=duration_ms,
        )
        headers.update(preset_headers)
        return Response(
            content=encode_audio(merged, effective.response_format),
            media_type=media_type_for(effective.response_format),
            headers=headers,
        )

    except OpenAIHTTPException:
        raise
    except Exception as exc:  # pragma: no cover — defensive
        logger.exception(
            "synthesize failed | provider=%s model=%s voice=%s err=%s",
            provider_name,
            model_name,
            voice_id,
            exc,
        )
        raise internal_error(f"Speech generation failed: {exc}") from exc
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                os.remove(tmp_path)
