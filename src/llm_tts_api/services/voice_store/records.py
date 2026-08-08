"""Voice record schema + id validation.

The :class:`VoiceRecord` dataclass is the single source of truth for voice
metadata across the FS, Postgres, and S3 backends. Repository implementations
serialize/deserialize this exact shape; CRUD endpoints and seed ingestion
construct/consume it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

VOICE_ID_PATTERN: str = r"^[a-z0-9_-]{1,64}$"
VOICE_ID_REGEX: re.Pattern[str] = re.compile(VOICE_ID_PATTERN)

#: Longest voice description kept. See :func:`normalize_description`.
MAX_DESCRIPTION_LENGTH: int = 280

VoiceSource = Literal["seed", "crud"]


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


@dataclass(slots=True)
class VoiceRecord:
    """Single voice metadata record.

    Fields mirror :class:`llm_tts_api.config.VoiceConfig` for the legacy
    synthesis-time consumers, plus voice-store metadata (id, consent flag,
    provenance, timestamps). Blob bytes are NOT part of this record — they
    are stored separately via :class:`VoiceBlobRepository`.
    """

    id: str
    transcript: str
    language: str
    consent_acknowledged: bool
    number_lang: str = ""
    target_db: float = -20.0
    temperature: float = 0.8
    top_p: float = 0.95
    max_sentences_per_chunk: int = 2
    #: How the voice SOUNDS, in prose — "gravelly and unhurried, an older man".
    #: Not an operator's note about the recording: a caller picking a voice for
    #: one of its speakers matches against this, so it describes what a listener
    #: hears rather than how the clip was made.
    description: str = ""
    #: The same qualities as short handles, for filtering rather than reading.
    tags: tuple[str, ...] = ()
    source: VoiceSource = "crud"
    created_at: datetime = field(default_factory=_utcnow)
    updated_at: datetime = field(default_factory=_utcnow)


def validate_voice_id(voice_id: str) -> str:
    """Validate a voice id against :data:`VOICE_ID_PATTERN`.

    Returns the id on success so callers can use it inline. Raises
    :class:`VoiceIdInvalidError` on rejection — the regex anchors `^$`,
    bans path separators, dots, and anything outside `[a-z0-9_-]`.
    """
    from llm_tts_api.services.voice_store.errors import VoiceIdInvalidError

    if not isinstance(voice_id, str) or not VOICE_ID_REGEX.match(voice_id):
        raise VoiceIdInvalidError(f"voice id {voice_id!r} must match {VOICE_ID_PATTERN}")
    return voice_id


def normalize_tags(tags: object) -> tuple[str, ...]:
    """Fold whatever arrived into lowercase, de-duplicated, order-preserving tags.

    Tags are matched, not read, so casing and stray whitespace are noise; two
    spellings of one tag would split a filter in half. Anything that is not a
    non-empty string is dropped rather than rejected — a tag list is metadata,
    and no voice should fail to load over one bad entry.
    """
    if not isinstance(tags, (list, tuple)):
        return ()
    seen: dict[str, None] = {}
    for tag in tags:
        if not isinstance(tag, str):
            continue
        folded = " ".join(tag.split()).casefold()
        if folded:
            seen.setdefault(folded, None)
    return tuple(seen)


def normalize_description(description: object) -> str:
    """Collapse whitespace and bound the length; anything unusable becomes empty.

    The bound is what keeps a description a description: it is repeated once per
    voice in the catalogue a model is asked to choose from, so an essay in one
    record costs every later prompt.
    """
    if not isinstance(description, str):
        return ""
    return " ".join(description.split())[:MAX_DESCRIPTION_LENGTH]
