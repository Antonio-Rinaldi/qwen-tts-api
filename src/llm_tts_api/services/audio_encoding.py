"""Turning synthesised WAV into the format that was asked for.

The pipeline synthesises WAV at whatever rate the model runs at. This module is
the one place that knows how to become something else, and the one place that
knows what to call it — three response sites used to spell out ``audio/wav`` by
hand, which is how a FLAC request came back labelled as WAV.

``wav`` is returned as the very same object, not an equivalent one. The adapter
parity gate hashes that path, and a format layer that re-encoded WAV on the way
through would break byte-compatibility for every existing caller in order to
serve two new ones.
"""

from __future__ import annotations

import io
from typing import Final, Literal

import numpy as np
import soundfile as sf  # type: ignore[import-untyped]

AudioFormat = Literal["wav", "wav24", "flac"]

#: What ``wav24`` means. Every model in the tree already runs at this rate, so
#: the resample below is the rare path, not the common one.
TARGET_RATE_WAV24: Final[int] = 24000

_MEDIA_TYPES: Final[dict[str, str]] = {
    "wav": "audio/wav",
    # Still a WAV file — the 24 is a rate, not a container.
    "wav24": "audio/wav",
    "flac": "audio/flac",
}

_SUFFIXES: Final[dict[str, str]] = {"wav": ".wav", "wav24": ".wav", "flac": ".flac"}

#: Every format this module can produce. The one list the request validator,
#: the preset cross-check and the response builder all read.
SUPPORTED_FORMATS: Final[frozenset[str]] = frozenset(_MEDIA_TYPES)


def media_type_for(response_format: str) -> str:
    """The Content-Type for a format."""
    return _MEDIA_TYPES[_known(response_format)]


def suffix_for(response_format: str) -> str:
    """The filename suffix for a format."""
    return _SUFFIXES[_known(response_format)]


def encode_audio(wav_bytes: bytes, response_format: str) -> bytes:
    """Return ``wav_bytes`` in the requested format.

    ``wav`` is identity. ``wav24`` is identity too when the model already runs
    at 24 kHz, which every model in this tree does — resampling 24 to 24 is
    quality lost for nothing.
    """
    fmt = _known(response_format)
    if fmt == "wav":
        return wav_bytes
    if fmt == "wav24":
        return _to_rate(wav_bytes, TARGET_RATE_WAV24)
    return _to_flac(wav_bytes)


def _known(response_format: str) -> str:
    if response_format not in _MEDIA_TYPES:
        raise ValueError(
            f"unknown response_format {response_format!r}; "
            f"known formats: {sorted(_MEDIA_TYPES)}"
        )
    return response_format


def _to_rate(wav_bytes: bytes, target_rate: int) -> bytes:
    samples, source_rate = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=False)
    if source_rate == target_rate:
        return wav_bytes

    # Polyphase rather than plain interpolation: it filters before decimating,
    # so a downsample does not fold high frequencies back in as noise. scipy
    # arrives with mlx-audio, which is a hard dependency of this service.
    from math import gcd

    from scipy.signal import resample_poly  # type: ignore[import-untyped]

    divisor = gcd(int(source_rate), int(target_rate))
    resampled = resample_poly(
        samples, int(target_rate) // divisor, int(source_rate) // divisor, axis=0
    )
    return _write(np.asarray(resampled, dtype=np.float32), target_rate, "WAV")


def _to_flac(wav_bytes: bytes) -> bytes:
    samples, rate = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=False)
    return _write(samples, int(rate), "FLAC")


def _write(samples: np.ndarray, rate: int, container: str) -> bytes:
    buffer = io.BytesIO()
    # PCM_16 throughout: it is what the pipeline already produces, so a
    # transcode adds a container and never a quantisation the caller did not
    # ask for.
    sf.write(buffer, samples, rate, format=container, subtype="PCM_16")
    return buffer.getvalue()
