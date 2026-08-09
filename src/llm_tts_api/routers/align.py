"""``POST /v1/tts/align`` — when each word of a known text is spoken.

Deliberately its own endpoint rather than a flag on synthesis. Three reasons,
in order of weight: the timings for a long passage run to several kilobytes,
which is the wrong size for a response header and the synthesis response is
binary audio; alignment is a different operation on a different input pair
(audio, text) and composes with anything that can produce a WAV, not only with
this service's synthesiser; and an endpoint nobody calls costs nothing, which
is the cleanest possible "off by default".
"""

from __future__ import annotations

import base64
import binascii
from typing import Annotated

import anyio.to_thread
from fastapi import APIRouter, Depends

from llm_tts_api.config import Settings
from llm_tts_api.dependencies import get_settings
from llm_tts_api.errors import invalid_request
from llm_tts_api.schemas.alignment import AlignedWord, AlignRequest, AlignResponse
from llm_tts_api.services.forced_alignment import align

router = APIRouter(tags=["tts"])


@router.post("/v1/tts/align", response_model=AlignResponse)
async def align_words(
    payload: AlignRequest,
    settings: Annotated[Settings, Depends(get_settings)],
) -> AlignResponse:
    """Time ``text`` against ``audio``.

    A malformed request is still a 400 — that is the caller's mistake and
    telling them is useful. Everything downstream of a well-formed one is
    best-effort: no model, an unreadable clip, an alignment that does not line
    up with the words, all answer with an empty list.
    """
    try:
        wav_bytes = base64.b64decode(payload.audio, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise invalid_request("audio must be base64-encoded WAV bytes", param="audio") from exc

    words = await anyio.to_thread.run_sync(
        lambda: align(
            wav_bytes,
            payload.text,
            aligner_model=settings.aligner_model,
            transcriber_model=settings.stt_model_default,
            language=payload.language,
        )
    )
    return AlignResponse(
        words=[
            AlignedWord(word=w.word, start_ms=w.start_ms, end_ms=w.end_ms) for w in words
        ]
    )
