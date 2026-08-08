"""Turning synthesised WAV into the format that was asked for.

The pipeline produces WAV at whatever rate the model runs at. A preset or a
request may ask for `flac` or `wav24`; until now both were accepted, neither
was delivered, and the loss was reported in a response header — so the shipped
`quality` preset asked for FLAC and returned `audio/wav`.

The rule that constrains everything here: **`wav` must come out byte-identical**.
The adapter parity gate hashes the default path, and a format layer that
rewrites WAV on its way through would break byte-compatibility for every
existing caller to serve two new ones.
"""

from __future__ import annotations

import io

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from llm_tts_api.services.audio_encoding import (
    TARGET_RATE_WAV24,
    encode_audio,
    media_type_for,
    suffix_for,
)


def _wav(rate: int = 24000, seconds: float = 0.05, freq: float = 440.0) -> bytes:
    """A real tone, so a transcode has something to preserve."""
    t = np.linspace(0.0, seconds, int(rate * seconds), endpoint=False)
    samples = (0.25 * np.sin(2 * np.pi * freq * t)).astype(np.float32)
    buf = io.BytesIO()
    sf.write(buf, samples, rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _seed(client: TestClient) -> None:
    """Give the fake provider a voice to speak with."""
    from tests.test_preset_resolution import _run, _seed_voice

    _run(_seed_voice(client))


def _read(data: bytes) -> tuple[np.ndarray, int, str]:
    with sf.SoundFile(io.BytesIO(data)) as handle:
        return handle.read(dtype="float32"), handle.samplerate, handle.format


class TestWav:
    def test_is_returned_untouched(self) -> None:
        # The parity gate hashes this path. Not "equivalent" — identical.
        source = _wav()

        assert encode_audio(source, "wav") is source

    def test_keeps_a_rate_that_is_not_24k(self) -> None:
        # `wav` means "whatever the model produced", not "resampled to
        # something"; only `wav24` asks for a rate.
        _, rate, _ = _read(encode_audio(_wav(rate=16000), "wav"))

        assert rate == 16000


class TestWav24:
    def test_passes_through_when_the_model_already_runs_at_24k(self) -> None:
        # Every model in the tree does. Resampling 24 → 24 is quality lost for
        # nothing, so this must not merely "produce 24k" — it must not touch it.
        source = _wav(rate=TARGET_RATE_WAV24)

        assert encode_audio(source, "wav24") is source

    @pytest.mark.parametrize("source_rate", [16000, 22050, 44100, 48000])
    def test_resamples_anything_else(self, source_rate: int) -> None:
        result = encode_audio(_wav(rate=source_rate, seconds=0.1), "wav24")
        samples, rate, fmt = _read(result)

        assert rate == TARGET_RATE_WAV24
        assert fmt == "WAV"
        # Duration survives the rate change; a resample that dropped or padded
        # samples would still "be 24k" and sound wrong.
        assert samples.shape[0] == pytest.approx(TARGET_RATE_WAV24 * 0.1, rel=0.02)

    def test_keeps_the_sound(self) -> None:
        # A resample that returned silence, or noise, would pass a rate check.
        samples, _, _ = _read(encode_audio(_wav(rate=48000, seconds=0.1), "wav24"))

        assert float(np.abs(samples).max()) > 0.1


class TestFlac:
    def test_produces_a_file_that_reads_back_as_flac(self) -> None:
        samples, rate, fmt = _read(encode_audio(_wav(), "flac"))

        assert fmt == "FLAC"
        assert rate == 24000
        assert samples.shape[0] > 0

    def test_is_lossless_within_16_bit(self) -> None:
        # FLAC is lossless; the only difference from the source should be the
        # 16-bit quantisation both sides already share.
        source = _wav()
        original, _, _ = _read(source)
        decoded, _, _ = _read(encode_audio(source, "flac"))

        assert np.allclose(original, decoded, atol=1e-4)

    def test_is_smaller_than_the_wav_it_came_from(self) -> None:
        source = _wav(seconds=0.5)

        assert len(encode_audio(source, "flac")) < len(source)

    def test_keeps_the_source_rate(self) -> None:
        _, rate, _ = _read(encode_audio(_wav(rate=16000), "flac"))

        assert rate == 16000


class TestTheMapping:
    @pytest.mark.parametrize(
        ("fmt", "media", "suffix"),
        [
            ("wav", "audio/wav", ".wav"),
            ("wav24", "audio/wav", ".wav"),
            ("flac", "audio/flac", ".flac"),
        ],
    )
    def test_names_a_media_type_and_a_suffix(self, fmt: str, media: str, suffix: str) -> None:
        # One place owns this. Three response sites used to spell `audio/wav`
        # out by hand, which is how `flac` came back labelled as WAV.
        assert media_type_for(fmt) == media
        assert suffix_for(fmt) == suffix

    def test_refuses_a_format_it_does_not_know(self) -> None:
        with pytest.raises(ValueError, match="ogg"):
            encode_audio(_wav(), "ogg")


#: `/v1/audio/speech` requires ``model`` — omitting it is a 422, not a fall
#: back to the server's default.
_SPEECH = {
    "input": "hello",
    "voice": "alloy",
    "model": "Qwen/Qwen3-TTS-12Hz-0.6B-Base",
}


class TestTheWire:
    """The formats as a caller actually receives them."""

    def test_openai_speech_serves_flac_as_flac(self, client: TestClient) -> None:
        # The reported bug in its other half: `/v1/audio/speech` hardcoded
        # `audio/wav` at three response sites.
        _seed(client)
        response = client.post(
            "/v1/audio/speech",
            json={**_SPEECH, "response_format": "flac"},
        )

        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("audio/flac")
        assert _read(response.content)[2] == "FLAC"

    def test_openai_speech_still_serves_wav_as_wav(self, client: TestClient) -> None:
        _seed(client)
        response = client.post(
            "/v1/audio/speech",
            json={**_SPEECH, "response_format": "wav"},
        )

        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("audio/wav")
        assert _read(response.content)[2] == "WAV"

    def test_an_unknown_format_is_still_refused(self, client: TestClient) -> None:
        _seed(client)
        response = client.post(
            "/v1/audio/speech",
            json={**_SPEECH, "response_format": "ogg"},
        )

        assert response.status_code == 400
        assert response.json()["error"]["param"] == "response_format"

    def test_a_streamed_non_wav_format_is_refused_rather_than_downgraded(
        self, client: TestClient
    ) -> None:
        # A FLAC container is written once at the end; there is nowhere to put
        # it in an unframed streamed body. Saying so beats sending a WAV
        # labelled as something else.
        _seed(client)
        response = client.post(
            "/v1/tts/synthesize",
            json={
                "input": "hello",
                "voice": "alloy",
                "provider": "mlx_audio",
                "response_format": "flac",
                "stream": True,
            },
        )

        assert response.status_code == 400
        assert response.json()["error"]["param"] == "response_format"
