"""Measuring when each word of a synthesised passage is actually spoken.

The TTS side returns audio and nothing else, so a caller that wants to follow
the words has to estimate them from word lengths. This measures them instead, by
transcribing the audio that was just produced and keeping the timings the
transcriber assigns.

**It is off unless asked for.** A second model has to be loaded and a second pass
run over every passage, on the same GPU the synthesis is using. That is a real
cost for a refinement, so `word_timestamps` defaults to false and the caller
opts in per request.

**Transcription is not alignment.** The transcriber reports what it HEARD, which
is not always what was sent: it mishears, it normalises numbers, it drops a
word. The timings are therefore mapped back onto the words that were actually
synthesised — see :func:`align_to_source` — so the answer always describes the
input text, never the transcript. A source word the transcriber missed is given
the gap between its neighbours rather than dropped, because a caller lighting up
words needs one entry per word.
"""

from __future__ import annotations

import io
import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

import soundfile as sf  # type: ignore[import-untyped]

from llm_tts_api.services.tts_providers.mlx_thread import run_on_mlx_thread

logger = logging.getLogger(__name__)

_model_cache: dict[str, Any] = {}


@dataclass(frozen=True, slots=True)
class WordTiming:
    """One word of the SOURCE text, and when it is spoken."""

    word: str
    start_ms: int
    end_ms: int


def word_timings(
    wav_bytes: bytes,
    source_text: str,
    *,
    model_name: str,
    language: str | None = None,
) -> list[WordTiming]:
    """Time every word of ``source_text`` against ``wav_bytes``.

    Returns an empty list when the transcriber is unavailable or produces
    nothing usable: this is a refinement on top of an estimate the caller can
    always fall back to, so it fails quiet rather than failing the synthesis
    that already succeeded.
    """
    words = split_source(source_text)
    if not words:
        return []
    try:
        heard = _transcribe(wav_bytes, model_name=model_name, language=language)
    except Exception:  # noqa: BLE001 - never fail a synthesis over a refinement
        logger.warning("word timestamps unavailable | model=%s", model_name, exc_info=True)
        return []
    if not heard:
        return []
    return align_to_source(words, heard)


def split_source(text: str) -> list[str]:
    """The words a caller will want back, in order."""
    return [token for token in re.split(r"\s+", text.strip()) if token]


def _transcribe(
    wav_bytes: bytes, *, model_name: str, language: str | None
) -> list[tuple[str, float, float]]:
    """(word, start seconds, end seconds), as heard."""
    model = _load(model_name)
    audio, sample_rate = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=False)
    if getattr(audio, "ndim", 1) > 1:
        audio = audio.mean(axis=1)

    def work() -> Any:
        return model.generate(
            audio,
            word_timestamps=True,
            language=language,
            verbose=False,
        )

    result = run_on_mlx_thread(work)
    heard: list[tuple[str, float, float]] = []
    for segment in getattr(result, "segments", None) or []:
        for word in segment.get("words") or []:
            text = str(word.get("word", "")).strip()
            if text:
                heard.append((text, float(word.get("start", 0.0)), float(word.get("end", 0.0))))
    del sample_rate
    return heard


def _load(model_name: str) -> Any:
    if model_name not in _model_cache:
        from mlx_audio.stt.utils import load_model  # type: ignore[import-untyped]

        # Loaded on the MLX thread for the same reason every other model is: the
        # state it captures belongs to the thread that created it.
        _model_cache[model_name] = run_on_mlx_thread(lambda: load_model(model_name))
    return _model_cache[model_name]


def _key(word: str) -> str:
    """A word reduced to what two spellings of it have in common."""
    folded = unicodedata.normalize("NFKD", word).casefold()
    return "".join(ch for ch in folded if ch.isalnum())


def align_to_source(
    source: list[str],
    heard: list[tuple[str, float, float]],
) -> list[WordTiming]:
    """Map heard timings onto the words that were sent.

    A greedy walk over both sequences, matching on the letters two spellings
    share. It is deliberately not a full edit-distance alignment: the two
    sequences are the same sentence, so they agree far more often than not, and
    a mismatch only has to be survived rather than resolved. A short lookahead
    absorbs the usual cases — a word misheard, a word split in two, a word
    dropped — and anything it cannot pair is interpolated afterwards.
    """
    matched: dict[int, tuple[float, float]] = {}
    at = 0
    for index, word in enumerate(source):
        key = _key(word)
        if not key:
            continue
        for offset in range(0, min(3, len(heard) - at)):
            candidate, start, end = heard[at + offset]
            if _key(candidate) == key:
                matched[index] = (start, end)
                at += offset + 1
                break

    return _fill_gaps(source, matched, total_end=heard[-1][2] if heard else 0.0)


def _fill_gaps(
    source: list[str],
    matched: dict[int, tuple[float, float]],
    *,
    total_end: float,
) -> list[WordTiming]:
    """Give every source word a span, interpolating the ones never matched.

    A caller lighting one word at a time needs an entry per word; a gap would
    read as a pause that is not in the audio.
    """
    if not matched:
        return []

    timings: list[WordTiming] = []
    known = sorted(matched)
    for index, word in enumerate(source):
        if index in matched:
            start, end = matched[index]
        else:
            before = [k for k in known if k < index]
            after = [k for k in known if k > index]
            start = matched[before[-1]][1] if before else 0.0
            end = matched[after[0]][0] if after else total_end
            if end < start:
                end = start
        timings.append(WordTiming(word=word, start_ms=int(start * 1000), end_ms=int(end * 1000)))

    # Never go backwards: a caller scanning for "the word at this position"
    # depends on the order being monotonic, and an interpolated span between two
    # matched neighbours can otherwise overlap them.
    for i in range(1, len(timings)):
        if timings[i].start_ms < timings[i - 1].start_ms:
            timings[i] = WordTiming(
                word=timings[i].word,
                start_ms=timings[i - 1].start_ms,
                end_ms=max(timings[i].end_ms, timings[i - 1].start_ms),
            )
    return timings
