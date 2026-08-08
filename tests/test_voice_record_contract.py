"""One voice field is spelled out in six places. This test is what links them.

``VoiceRecord`` is the source of truth and everything else re-enumerates it by
hand: the fs_json serializer writes the field names as literal keys and reads
them back one by one, Postgres lists them in a DDL, again in ``_COLUMNS``, and
once more as INSERT placeholders, the HTTP edge repeats them in
``VoiceResponse``, and the router copies them across in ``_record_to_response``.

Each copy fails differently, which is why they are all checked here: a field
missing from the serializer is silently dropped, one missing from the
placeholder tuple raises on the first write, and one missing from the router
mapper is a 500 on every read, landing nowhere near the omission.

The copies are compared against the dataclass rather than against a list
written out here — a list would just be a seventh copy to forget.
"""

from __future__ import annotations

import dataclasses
import inspect
import re

from llm_tts_api.routers import voices as voices_router
from llm_tts_api.schemas.voices import VoiceResponse
from llm_tts_api.services.voice_store import fs_json_metadata, postgres_metadata
from llm_tts_api.services.voice_store.records import VoiceRecord

RECORD_FIELDS = tuple(f.name for f in dataclasses.fields(VoiceRecord))


def _ddl_columns() -> tuple[str, ...]:
    """Column names from the CREATE TABLE body, in declaration order."""
    body = postgres_metadata._CREATE_TABLE_SQL.split("(", 1)[1].rsplit(")", 1)[0]
    names = []
    for line in body.splitlines():
        stripped = line.strip().rstrip(",")
        if not stripped:
            continue
        names.append(stripped.split()[0])
    return tuple(names)


def _select_columns() -> tuple[str, ...]:
    return tuple(c.strip() for c in postgres_metadata._COLUMNS.split(","))


def _insert_placeholder_count() -> int:
    """How many ``%s`` the INSERT promises to supply."""
    text = inspect.getsource(postgres_metadata.PostgresMetadataRepository.create)
    values = re.search(r"VALUES \(([^)]*)\)", text)
    assert values is not None, "the INSERT no longer has a VALUES clause"
    return values.group(1).count("%s")


def test_the_fs_json_serializer_writes_every_field() -> None:
    record = VoiceRecord(id="v1", transcript="t", language="en", consent_acknowledged=True)
    assert tuple(fs_json_metadata._serialize_record(record)) == RECORD_FIELDS


def test_the_fs_json_round_trip_preserves_every_field() -> None:
    # Serialisation alone can be complete while the reader drops a key.
    record = VoiceRecord(id="v1", transcript="t", language="en", consent_acknowledged=True)
    restored = fs_json_metadata._deserialize_record(fs_json_metadata._serialize_record(record))
    assert restored == record


def test_the_postgres_table_declares_every_field() -> None:
    assert _ddl_columns() == RECORD_FIELDS


def test_the_postgres_select_list_names_every_field() -> None:
    assert _select_columns() == RECORD_FIELDS


def test_the_insert_supplies_one_placeholder_per_column() -> None:
    assert _insert_placeholder_count() == len(RECORD_FIELDS)


def test_the_http_response_exposes_every_field() -> None:
    assert tuple(VoiceResponse.model_fields) == RECORD_FIELDS


def test_the_router_mapper_fills_every_field_it_exposes() -> None:
    """Declaring the field on the schema is not the same as populating it."""
    record = VoiceRecord(
        id="v1",
        transcript="t",
        language="en",
        consent_acknowledged=True,
        description="gravelly and unhurried",
        tags=("older", "male"),
    )
    response = voices_router._record_to_response(record)

    assert response.model_dump() == {
        **{f: getattr(record, f) for f in RECORD_FIELDS if f != "tags"},
        "tags": list(record.tags),
    }


def test_the_list_summary_carries_what_a_chooser_reads() -> None:
    # The catalogue is the list response. A summary without the description
    # forces a fetch per voice to answer "which of these sounds right".
    record = VoiceRecord(
        id="v1",
        transcript="t",
        language="en",
        consent_acknowledged=True,
        description="bright, quick, young",
        tags=("young",),
    )
    summary = voices_router._record_to_summary(record)

    assert summary.description == record.description
    assert summary.tags == list(record.tags)
