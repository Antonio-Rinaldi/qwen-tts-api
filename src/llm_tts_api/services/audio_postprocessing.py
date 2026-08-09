from __future__ import annotations

import io
import wave
from typing import Any

import numpy as np

_SAMPLE_WIDTH_DTYPES: dict[int, Any] = {2: np.int16, 4: np.int32}


def _dtype_for_width(sample_width: int) -> Any:
    """Map WAV sample width to the corresponding signed integer dtype."""
    return _SAMPLE_WIDTH_DTYPES.get(sample_width)


#: How much of the end to inspect when asking whether a generation finished.
_TAIL_MS = 30
#: Tail loudness, relative to the clip's own RMS, above which the audio was
#: still going when it stopped. Measured: a clip that ends naturally decays to
#: a small fraction; a cut one came in at roughly half, and at 30 ms often above.
_CUT_TAIL_RATIO = 0.35
#: Ramp applied to a cut tail. Long enough to remove the discontinuity, short
#: enough not to swallow a final consonant that IS there.
_FADE_MS = 15
#: Silence appended after a cut tail, so the last phoneme has somewhere to land
#: instead of butting against the end of the file.
_PAD_MS = 120


def tail_was_cut(wav_bytes: bytes) -> bool:
    """Whether this clip stops while sound is still being produced.

    The model emits EOS early sometimes: the waveform ends mid-slope at a third
    of full amplitude rather than decaying. Measured on a real passage, the last
    30 ms carried an RMS of 1434 against 3276 for the whole clip, and the final
    samples were climbing.

    Cheap enough to run on every clip, and only advisory — the caller decides
    what to do about it.
    """
    audio = _samples(wav_bytes)
    if audio is None:
        return False
    values, _, frame_rate, _ = audio
    tail_len = max(1, int(frame_rate * _TAIL_MS / 1000))
    if values.size <= tail_len:
        return False
    # Float first: squaring int16 samples overflows the dtype and both figures
    # come back as noise, which reads as "cut" for everything.
    as_float = values.astype(np.float64)
    overall = float(np.sqrt(np.mean(np.square(as_float))))
    if overall <= 1e-9:
        return False
    tail = float(np.sqrt(np.mean(np.square(as_float[-tail_len:]))))
    return tail / overall > _CUT_TAIL_RATIO


def soften_tail(wav_bytes: bytes) -> bytes:
    """Ramp a clip down and give it a moment of silence.

    This does NOT restore what the model failed to say — nothing downstream can,
    and the loss measures in tens of milliseconds, the release of a final
    consonant. What it removes is the discontinuity, which is what a listener
    actually hears: a click, and a last word that stops as if the recording were
    yanked away.

    A retry was the other option and is worse here. The model is sampled, so a
    second attempt produces different audio of a different length for the same
    text, and on the streaming path the earlier pieces are already playing —
    re-running the chunk would repeat words the listener has heard.
    """
    audio = _samples(wav_bytes)
    if audio is None:
        return wav_bytes
    values, sample_width, frame_rate, channels = audio

    fade_len = min(values.size, max(1, int(frame_rate * _FADE_MS / 1000)))
    faded = values.astype(np.float32)
    faded[-fade_len:] *= np.linspace(1.0, 0.0, fade_len, dtype=np.float32)

    pad = np.zeros(int(frame_rate * _PAD_MS / 1000) * channels, dtype=values.dtype)
    out_values = np.concatenate([faded.astype(values.dtype), pad])
    return _rewrite(wav_bytes, out_values, sample_width, frame_rate, channels)


def _samples(wav_bytes: bytes) -> tuple[Any, int, int, int] | None:
    """Decode to a flat integer sample array, or None if unreadable."""
    if not wav_bytes:
        return None
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            channels = reader.getnchannels()
            sample_width = reader.getsampwidth()
            frame_rate = reader.getframerate()
            raw = reader.readframes(reader.getnframes())
    except (wave.Error, EOFError):
        return None
    dtype = _dtype_for_width(sample_width)
    if dtype is None:
        return None
    values = np.frombuffer(raw, dtype=dtype)
    if values.size == 0:
        return None
    return values, sample_width, frame_rate, channels


def _rewrite(
    original: bytes, values: Any, sample_width: int, frame_rate: int, channels: int
) -> bytes:
    with wave.open(io.BytesIO(original), "rb") as reader:
        comptype, compname = reader.getcomptype(), reader.getcompname()
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(sample_width)
        writer.setframerate(frame_rate)
        writer.setcomptype(comptype, compname)
        writer.writeframes(values.tobytes())
    return out.getvalue()


def normalize_wav_rms(wav_bytes: bytes, target_db: float) -> bytes:
    """Normalize a WAV payload to a target RMS level in dBFS.

    Args:
        wav_bytes: Raw WAV bytes.
        target_db: Desired RMS level in dBFS.

    Returns:
        New WAV bytes normalized at the target level.
    """

    if not wav_bytes:
        return wav_bytes

    with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
        channels = reader.getnchannels()
        sample_width = reader.getsampwidth()
        frame_rate = reader.getframerate()
        comptype = reader.getcomptype()
        compname = reader.getcompname()
        raw_frames = reader.readframes(reader.getnframes())

    dtype = _dtype_for_width(sample_width)
    if dtype is None:
        return wav_bytes

    int_audio = np.frombuffer(raw_frames, dtype=dtype)
    if int_audio.size == 0:
        return wav_bytes

    scale = float(np.iinfo(dtype).max)
    float_audio = int_audio.astype(np.float32) / scale
    rms = float(np.sqrt(np.mean(np.square(float_audio))))
    if rms <= 1e-9:
        return wav_bytes

    target_rms = float(10 ** (target_db / 20.0))
    normalized = np.clip(float_audio * (target_rms / rms), -1.0, 1.0)
    out_frames = (normalized * scale).astype(dtype).tobytes()

    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(sample_width)
        writer.setframerate(frame_rate)
        writer.setcomptype(comptype, compname)
        writer.writeframes(out_frames)

    return out.getvalue()
