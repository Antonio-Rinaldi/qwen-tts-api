from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class AlignRequest(BaseModel):
    """Audio, and the text it is known to speak."""

    model_config = ConfigDict(extra="forbid")

    #: WAV bytes, base64. JSON rather than multipart because the caller already
    #: holds the audio in memory and every other endpoint here speaks JSON.
    audio: str = Field(min_length=1)
    text: str = Field(min_length=1)
    #: Named in full, the way the aligner names languages ("Italian").
    language: str = "Italian"


class AlignedWord(BaseModel):
    """One word of the SUBMITTED text, and when it is spoken."""

    word: str
    start_ms: int
    end_ms: int


class AlignResponse(BaseModel):
    """One entry per word, or none at all.

    Empty is a valid answer, not an error: alignment refines an estimate the
    caller can already make, so a deployment without a model — or a model that
    could not line up with the text — leaves the caller exactly where it was.
    """

    words: list[AlignedWord] = Field(default_factory=list)
