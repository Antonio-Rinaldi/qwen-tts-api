"""Timing known text against the audio that speaks it.

Two ways to answer the same question, and the caller is told neither:

- **Forced alignment**, when a model for it is configured. The text is already
  known, so there is nothing to recognise — the model only has to say when each
  word of THAT text is spoken. Exact, and nothing to reconcile afterwards.
- **Transcription**, otherwise. :mod:`llm_tts_api.services.word_timestamps`
  transcribes and maps the timings back onto the words that were sent, which is
  strictly more work and strictly less certain, and exists because a deployment
  without the aligner should still be able to answer.

Both fail quiet — an empty list, never an exception. The caller is refining an
estimate it already has, so a missing answer costs it nothing and a raised one
would cost it a request.
"""

from __future__ import annotations

import io
import logging
from typing import Any

import numpy as np
import soundfile as sf  # type: ignore[import-untyped]

from llm_tts_api.services.tts_providers.mlx_thread import run_on_mlx_thread
from llm_tts_api.services.word_timestamps import WordTiming, split_source, word_timings

logger = logging.getLogger(__name__)

_model_cache: dict[str, Any] = {}


def align(
    wav_bytes: bytes,
    text: str,
    *,
    aligner_model: str,
    transcriber_model: str,
    language: str = "Italian",
) -> list[WordTiming]:
    """When each word of ``text`` is spoken in ``wav_bytes``.

    ``aligner_model`` empty falls through to the transcriber, which is how a
    deployment turns forced alignment off without losing the feature.
    """
    if not text.strip() or not wav_bytes:
        return []
    if aligner_model:
        aligned = _align_with_model(wav_bytes, text, aligner_model, language)
        if aligned:
            return aligned
        # An aligner that answered nothing is a fault, not an answer: fall
        # through rather than report silence as a result.
        logger.warning("forced alignment produced nothing | model=%s", aligner_model)
    if transcriber_model:
        return word_timings(
            wav_bytes, text, model_name=transcriber_model, language=_iso(language)
        )
    return []


def _align_with_model(
    wav_bytes: bytes, text: str, model_name: str, language: str
) -> list[WordTiming]:
    try:
        model = _load(model_name)
        audio = _mono(wav_bytes, int(getattr(model, "sample_rate", 16000)))
        result = run_on_mlx_thread(lambda: model.generate(audio, text, language=language))
    except Exception:  # noqa: BLE001 - a refinement never fails its caller
        logger.warning("forced aligner unavailable | model=%s", model_name, exc_info=True)
        return []

    first = result[0] if isinstance(result, list) else result
    items = getattr(first, "items", None) or []
    timings = [
        WordTiming(
            word=str(item.text),
            start_ms=int(float(item.start_time) * 1000),
            end_ms=int(float(item.end_time) * 1000),
        )
        for item in items
        if str(item.text).strip()
    ]

    return _widen_empty_spans(_onto_source_words(text, timings))


def _speakable(word: str) -> bool:
    """Whether the aligner will return a span for this word.

    Its tokeniser splits on whitespace and then strips from each token
    everything that is not a letter, a digit or an apostrophe — **dropping the
    token when nothing survives**. A lone dash, an ellipsis, a stray quote:
    gone. Ours keeps them, so comparing the two counts directly compares
    different things, and a single such token in a hundred and twenty was enough
    to throw a whole passage away.
    """
    return any(ch.isalnum() or ch == "'" for ch in word)


def _onto_source_words(text: str, spans: list[WordTiming]) -> list[WordTiming]:
    """Put the aligner's spans back on the words a caller will render.

    The caller lights words against what is on screen, so it needs an entry per
    rendered word — including the punctuation-only ones the aligner never spoke.
    Those take the instant their neighbour ends, which is where they sit in the
    reading anyway.

    A count that still disagrees means the aligner understood a different text.
    Nothing here is trustworthy then, and the caller's own estimate is better.
    """
    words = split_source(text)
    spoken = [index for index, word in enumerate(words) if _speakable(word)]
    if len(spans) != len(spoken):
        logger.warning(
            "alignment returned %d spans for %d speakable words (%d rendered); "
            "leaving it to the caller",
            len(spans),
            len(spoken),
            len(words),
        )
        return []

    by_index = dict(zip(spoken, spans, strict=True))
    out: list[WordTiming] = []
    for index, word in enumerate(words):
        span = by_index.get(index)
        if span is None:
            at = out[-1].end_ms if out else 0
            out.append(WordTiming(word=word, start_ms=at, end_ms=at))
        else:
            out.append(WordTiming(word=word, start_ms=span.start_ms, end_ms=span.end_ms))
    return out


def _widen_empty_spans(timings: list[WordTiming]) -> list[WordTiming]:
    """Give a zero-length span somewhere to live.

    The aligner sometimes reports start == end on a short leading word —
    measured: "Il" came back as 160–160 ms. A caller asking which word is being
    spoken at a position tests ``start <= t < end``, so such a word can never be
    the answer and would simply never light. Extending it to where the next word
    begins is the honest reading: the audio between them belongs to it.
    """
    widened = list(timings)
    for i, timing in enumerate(widened):
        if timing.end_ms > timing.start_ms:
            continue
        next_start = widened[i + 1].start_ms if i + 1 < len(widened) else timing.start_ms + 1
        widened[i] = WordTiming(
            word=timing.word,
            start_ms=timing.start_ms,
            end_ms=max(next_start, timing.start_ms + 1),
        )
    return widened


def _load(model_name: str) -> Any:
    if model_name not in _model_cache:
        from mlx_audio.stt.utils import load_model  # type: ignore[import-untyped]

        # On the MLX thread, like every model here: the state it captures
        # belongs to the thread that created it, and this one shares the GPU
        # with synthesis, which the single thread also serialises.
        _model_cache[model_name] = run_on_mlx_thread(lambda: load_model(model_name))
    return _model_cache[model_name]


def _mono(wav_bytes: bytes, target_rate: int) -> np.ndarray:
    """Mono samples at the rate the model expects.

    The resampling is not cosmetic. The model takes a bare array and assumes it
    arrives at :attr:`sample_rate`, so audio at any other rate is timed against
    the wrong clock — measured on 24 kHz synthesis: a 3.9 s clip came back with
    its last word ending at 5.84 s, exactly the 24/16 ratio. Nothing about the
    result looks wrong until it is compared with the audio's own duration.
    """
    audio, rate = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=False)
    array = np.asarray(audio)
    if array.ndim > 1:
        array = array.mean(axis=1)
    if rate == target_rate or array.size == 0:
        return array
    # Linear interpolation: this is speech being fed to a model that will
    # mel-spectrogram it, not audio anyone listens to, so the artefacts of a
    # cheap resample are far below what the alignment can resolve.
    count = max(1, int(round(array.size * target_rate / rate)))
    source = np.linspace(0.0, array.size - 1, num=array.size, dtype=np.float64)
    target = np.linspace(0.0, array.size - 1, num=count, dtype=np.float64)
    resampled: np.ndarray = np.interp(target, source, array).astype(np.float32)
    return resampled


#: The aligner names languages in full; the transcriber wants a code.
_ISO = {"Italian": "it", "English": "en", "Spanish": "es", "French": "fr", "German": "de"}


def _iso(language: str) -> str | None:
    return _ISO.get(language)
