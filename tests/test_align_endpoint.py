"""``POST /v1/tts/align``.

The endpoint's job is small — decode, delegate, shape the answer — so what is
worth pinning is where it draws the line between "your mistake" and "no answer
available". A malformed request is the caller's and is told; everything after
that is best-effort, because alignment refines an estimate the caller already
has and must never cost it a request.
"""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from llm_tts_api.services.word_timestamps import WordTiming

AUDIO = base64.b64encode(b"RIFF....WAVEfmt ").decode()


def test_returns_one_entry_per_word(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "llm_tts_api.routers.align.align",
        lambda *a, **k: [WordTiming("Due", 0, 400), WordTiming("monete", 400, 1000)],
    )

    response = client.post("/v1/tts/align", json={"audio": AUDIO, "text": "Due monete"})

    assert response.status_code == 200
    assert response.json() == {
        "words": [
            {"word": "Due", "start_ms": 0, "end_ms": 400},
            {"word": "monete", "start_ms": 400, "end_ms": 1000},
        ]
    }


def test_no_alignment_available_is_an_empty_list_not_an_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No model configured, an unreadable clip, an alignment that did not line up
    # with the words: all the same outcome, because the caller's next move is
    # the same — keep the estimate it already had.
    monkeypatch.setattr("llm_tts_api.routers.align.align", lambda *a, **k: [])

    response = client.post("/v1/tts/align", json={"audio": AUDIO, "text": "Due monete"})

    assert response.status_code == 200
    assert response.json() == {"words": []}


def test_audio_that_is_not_base64_is_the_caller_s_mistake(client: TestClient) -> None:
    response = client.post("/v1/tts/align", json={"audio": "not base64!!", "text": "x"})

    assert response.status_code == 400
    assert response.json()["error"]["param"] == "audio"


def test_an_empty_text_is_rejected_by_the_schema(client: TestClient) -> None:
    response = client.post("/v1/tts/align", json={"audio": AUDIO, "text": ""})

    assert response.status_code == 422


def test_unknown_fields_are_rejected(client: TestClient) -> None:
    # `extra="forbid"`, like every other request schema here: a misspelled knob
    # that is silently ignored is worse than one that is refused.
    response = client.post(
        "/v1/tts/align", json={"audio": AUDIO, "text": "x", "langauge": "Italian"}
    )

    assert response.status_code == 422


def test_the_language_reaches_the_aligner(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    def spy(wav: bytes, text: str, **kwargs: object) -> list[WordTiming]:
        seen.update(kwargs)
        seen["text"] = text
        return []

    monkeypatch.setattr("llm_tts_api.routers.align.align", spy)
    client.post("/v1/tts/align", json={"audio": AUDIO, "text": "ciao", "language": "English"})

    assert seen["language"] == "English"
    assert seen["text"] == "ciao"


def test_a_zero_length_span_is_widened_to_the_next_word() -> None:
    # Measured against the real aligner: a short leading word came back as
    # 160-160 ms. A caller asking "which word at this position" tests
    # `start <= t < end`, so a zero-length span can never be the answer and the
    # word would simply never light.
    from llm_tts_api.services.forced_alignment import _widen_empty_spans

    widened = _widen_empty_spans(
        [WordTiming("Il", 120, 120), WordTiming("porto", 160, 560)]
    )

    # It runs up to exactly where the next word begins — the audio between them
    # belongs to it — and its neighbour is untouched.
    assert widened[0] == WordTiming("Il", 120, 160)
    assert widened[1] == WordTiming("porto", 160, 560)


def test_a_zero_length_span_on_the_last_word_still_gets_a_moment() -> None:
    from llm_tts_api.services.forced_alignment import _widen_empty_spans

    widened = _widen_empty_spans([WordTiming("fine", 900, 900)])

    assert widened[0].end_ms > widened[0].start_ms


def test_punctuation_only_words_do_not_throw_the_passage_away() -> None:
    # The aligner drops a token that is nothing but punctuation, so its span
    # count is smaller than the number of rendered words. Comparing the two
    # directly discarded whole passages — one lone dash in a hundred and twenty
    # words was enough.
    from llm_tts_api.services.forced_alignment import _onto_source_words

    out = _onto_source_words(
        "uno — due",
        [WordTiming("uno", 0, 400), WordTiming("due", 500, 900)],
    )

    assert [w.word for w in out] == ["uno", "—", "due"]
    # The dash takes the instant its neighbour ends: it is in the reading, but
    # nothing was spoken for it.
    assert (out[1].start_ms, out[1].end_ms) == (400, 400)
    assert (out[2].start_ms, out[2].end_ms) == (500, 900)


def test_an_alignment_of_a_different_text_is_still_refused() -> None:
    from llm_tts_api.services.forced_alignment import _onto_source_words

    assert _onto_source_words("uno due tre", [WordTiming("uno", 0, 400)]) == []


def test_an_apostrophe_keeps_a_word_speakable() -> None:
    from llm_tts_api.services.forced_alignment import _onto_source_words

    out = _onto_source_words("l'aria", [WordTiming("l'aria", 0, 500)])

    assert [w.word for w in out] == ["l'aria"]
