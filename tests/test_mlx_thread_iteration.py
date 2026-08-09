"""Handing an iterator across the MLX thread.

The properties that matter are not "does it yield the items" — they are what
happens at the edges, because there is exactly ONE MLX thread and every
synthesis in the process goes through it. A producer left blocked there does
not fail a request, it stops the service.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import pytest

from llm_tts_api.services.tts_providers.mlx_thread import (
    iterate_on_mlx_thread,
    run_on_mlx_thread,
    shutdown_mlx_thread,
)


@pytest.fixture(autouse=True)
def _fresh_thread() -> Iterator[None]:
    yield
    shutdown_mlx_thread()


def test_yields_every_item_in_order() -> None:
    assert list(iterate_on_mlx_thread(lambda: iter([1, 2, 3]))) == [1, 2, 3]


def test_runs_the_producer_on_the_mlx_thread() -> None:
    # The whole point: the model may only be touched from that thread.
    names: list[str] = []

    def produce() -> Iterator[int]:
        names.append(threading.current_thread().name)
        yield 1

    list(iterate_on_mlx_thread(produce))

    assert names and names[0].startswith("mlx")


def test_raises_the_producer_s_error_in_the_consumer() -> None:
    def produce() -> Iterator[int]:
        yield 1
        raise ValueError("decoder gave up")

    seen = []
    with pytest.raises(ValueError, match="decoder gave up"):
        for item in iterate_on_mlx_thread(produce):
            seen.append(item)

    # The items before the failure are still delivered: a passage that breaks
    # halfway has still produced real audio for the first half.
    assert seen == [1]


def test_does_not_run_ahead_of_a_slow_consumer() -> None:
    # A model will decode a whole passage into memory while nobody reads it.
    produced: list[int] = []

    def produce() -> Iterator[int]:
        for i in range(10):
            produced.append(i)
            yield i

    stream = iterate_on_mlx_thread(produce, buffer=2)
    next(stream)
    time.sleep(0.3)

    # One consumed, at most the buffer plus the item in flight ahead of it.
    assert len(produced) <= 4, produced
    stream.close()


def test_an_abandoned_stream_frees_the_thread() -> None:
    # This is the one that matters. A disconnected client abandons the
    # generator; if the producer stays blocked on a full queue, the single MLX
    # thread never comes back and every later synthesis hangs behind it.
    def produce() -> Iterator[int]:
        yield from range(1000)

    stream = iterate_on_mlx_thread(produce, buffer=1)
    next(stream)
    stream.close()

    # The thread must be usable immediately afterwards.
    done = run_on_mlx_thread(lambda: "free")
    assert done == "free"


def test_an_empty_producer_completes() -> None:
    assert list(iterate_on_mlx_thread(lambda: iter([]))) == []
