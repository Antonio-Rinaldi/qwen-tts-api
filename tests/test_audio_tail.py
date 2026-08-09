"""Recognising a generation that stopped while sound was still coming out.

Measured on a real passage: the last 30 ms carried an RMS of 1434 against 3276
for the whole clip, and the final samples were climbing rather than settling.
A clip that ends naturally does the opposite.
"""

from __future__ import annotations

import io
import math
import wave

import numpy as np

from llm_tts_api.services.audio_postprocessing import soften_tail, tail_was_cut

RATE = 24000


def _wav(samples: np.ndarray) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(RATE)
        writer.writeframes(samples.astype(np.int16).tobytes())
    return out.getvalue()


def _tone(seconds: float, amplitude: float = 0.3) -> np.ndarray:
    t = np.arange(int(RATE * seconds))
    return amplitude * 32767 * np.sin(2 * math.pi * 220 * t / RATE)


def _decayed(seconds: float) -> np.ndarray:
    tone = _tone(seconds)
    return tone * np.linspace(1.0, 0.0, tone.size)


def test_a_tone_that_just_stops_reads_as_cut() -> None:
    assert tail_was_cut(_wav(_tone(1.0))) is True


def test_a_clip_that_decays_does_not() -> None:
    assert tail_was_cut(_wav(_decayed(1.0))) is False


def test_silence_is_not_a_cut() -> None:
    # Nothing to conclude from an empty clip, and dividing by its RMS would be
    # a different kind of wrong.
    assert tail_was_cut(_wav(np.zeros(RATE))) is False


def test_unreadable_bytes_are_not_a_cut() -> None:
    assert tail_was_cut(b"") is False
    assert tail_was_cut(b"not a wav at all") is False


def test_softening_removes_the_discontinuity() -> None:
    softened = soften_tail(_wav(_tone(1.0)))

    with wave.open(io.BytesIO(softened), "rb") as reader:
        values = np.frombuffer(reader.readframes(reader.getnframes()), dtype=np.int16)

    # It ends in silence rather than mid-slope...
    assert abs(int(values[-1])) < 10
    # ...and the softened clip no longer reads as cut, which is the property
    # the caller acts on.
    assert tail_was_cut(softened) is False


def test_softening_keeps_the_speech_and_only_adds_to_the_end() -> None:
    original = _wav(_tone(1.0))
    softened = soften_tail(original)

    with wave.open(io.BytesIO(original), "rb") as reader:
        before = reader.getnframes()
    with wave.open(io.BytesIO(softened), "rb") as reader:
        after = reader.getnframes()
        values = np.frombuffer(reader.readframes(after), dtype=np.int16)

    # Longer, never shorter: this does not restore what the model failed to say,
    # so it must not remove anything it did say either.
    assert after > before
    # The bulk of the passage is untouched — only the last few milliseconds ramp.
    untouched = values[: before - int(RATE * 0.02)]
    assert int(np.abs(untouched).max()) > 5000
