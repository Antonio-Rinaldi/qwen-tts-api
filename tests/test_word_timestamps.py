"""Mapping heard timings back onto the words that were sent.

The transcriber reports what it heard, which is not always what was
synthesised. Everything here is about surviving that gap: the answer must
describe the SOURCE text — one entry per word, in order — whatever the
transcript did.
"""

from __future__ import annotations

from llm_tts_api.services.word_timestamps import align_to_source, split_source


def heard(*items: tuple[str, float, float]) -> list[tuple[str, float, float]]:
    return list(items)


def test_splits_the_source_into_words() -> None:
    assert split_source("  Due monete\nd'argento.  ") == ["Due", "monete", "d'argento."]
    assert split_source("   ") == []


def test_a_clean_transcript_times_every_word() -> None:
    source = ["Due", "monete", "d'argento."]
    timings = align_to_source(
        source, heard(("Due", 0.0, 0.4), ("monete", 0.4, 1.0), ("d'argento", 1.0, 1.8))
    )

    assert [t.word for t in timings] == source
    assert (timings[0].start_ms, timings[0].end_ms) == (0, 400)
    assert timings[2].end_ms == 1800


def test_punctuation_and_case_do_not_stop_a_match() -> None:
    # The transcriber punctuates and capitalises to its own taste; the words are
    # the same words.
    timings = align_to_source(
        ["Ferro,", "davvero!"], heard(("ferro", 0.0, 0.5), ("Davvero", 0.5, 1.2))
    )

    assert [(t.start_ms, t.end_ms) for t in timings] == [(0, 500), (500, 1200)]


def test_a_misheard_word_still_gets_a_span() -> None:
    # "monete" came back as something else. Its time is the gap its neighbours
    # leave, because a caller lighting one word at a time cannot skip an entry.
    source = ["Due", "monete", "d'argento"]
    timings = align_to_source(
        source, heard(("Due", 0.0, 0.4), ("moneta", 0.4, 1.0), ("d'argento", 1.0, 1.8))
    )

    assert len(timings) == 3
    assert timings[1].start_ms == 400
    assert timings[1].end_ms == 1000


def test_a_dropped_word_is_interpolated_between_its_neighbours() -> None:
    source = ["uno", "due", "tre"]
    timings = align_to_source(source, heard(("uno", 0.0, 0.5), ("tre", 1.5, 2.0)))

    assert [t.word for t in timings] == source
    assert timings[1].start_ms == 500
    assert timings[1].end_ms == 1500


def test_spans_never_go_backwards() -> None:
    # Order is what a caller scans; an interpolated span that overlaps its
    # neighbour would light two words at once, or the wrong one.
    source = ["a", "b", "c", "d"]
    timings = align_to_source(
        source, heard(("a", 0.0, 1.0), ("d", 0.2, 0.4))
    )

    starts = [t.start_ms for t in timings]
    assert starts == sorted(starts), starts


def test_a_transcript_that_matches_nothing_yields_nothing() -> None:
    # Better no timings than timings for other words: the caller has a derived
    # estimate to fall back on.
    assert align_to_source(["uno", "due"], heard(("xyz", 0.0, 1.0))) == []


def test_no_transcript_at_all_yields_nothing() -> None:
    assert align_to_source(["uno"], []) == []
