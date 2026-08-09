"""The one thread MLX models are allowed to live on.

An mlx-audio model captures per-thread state when it loads — the Qwen3 speech
tokenizer's ICL path among it — and using it from any other thread fails with
``RuntimeError: There is no Stream(gpu, 0) in current thread``. Setting the
default device or stream on the calling thread does NOT help: the state is
inside the model, not in the ambient stream.

The server loads models during startup on the main thread and then synthesises
through ``anyio.to_thread.run_sync``, which is always a different thread, so
every cloned-voice request fails. Pinning both the load and the generation to
one dedicated thread is what makes them agree.

One thread, not a pool: two threads would reintroduce the same mismatch, and
generation is serialised by a per-model lock anyway, so there is nothing to
gain from a second.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from queue import Empty, Full, Queue
from threading import Event, Lock
from typing import TypeVar

_T = TypeVar("_T")

_executor: ThreadPoolExecutor | None = None
_executor_lock = Lock()

#: How long a blocked put/get waits before re-checking whether the other side
#: is still there. Short enough that an abandoned stream frees the MLX thread
#: promptly, long enough not to spin.
_POLL_SECONDS = 0.1


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx")
        return _executor


def run_on_mlx_thread(work: Callable[[], _T]) -> _T:
    """Run ``work`` on the MLX thread and return its result.

    Blocking by design: the caller is already on a worker thread that
    ``anyio.to_thread`` gave the request, so waiting here occupies that thread
    rather than the event loop. Exceptions propagate unchanged, so a provider's
    own error handling keeps working.
    """
    future: Future[_T] = _get_executor().submit(work)
    return future.result()


class _Failed:
    """Carries an exception across the queue so it can be re-raised in order."""

    __slots__ = ("error",)

    def __init__(self, error: BaseException) -> None:
        self.error = error


_DONE = object()


def iterate_on_mlx_thread(
    make_iterator: Callable[[], Iterator[_T]],
    *,
    buffer: int = 2,
) -> Iterator[_T]:
    """Consume an iterator that must run on the MLX thread, item by item.

    :func:`run_on_mlx_thread` returns one value, which is enough for a whole
    synthesis and not enough for a streaming one: the point is to hand each
    piece over as it is produced. So the iterator runs there and pushes into a
    queue this generator drains.

    **The queue is bounded**, because the producer is a model that will happily
    decode a whole passage into memory while nobody reads it; a small buffer
    keeps it roughly in step with the consumer.

    **An abandoned stream must not wedge the thread.** There is exactly one MLX
    thread and every synthesis in the process goes through it, so a producer
    left blocked on a full queue — which is what a disconnected client would
    cause — would stop the service, not just that request. The producer
    therefore puts with a timeout and gives up as soon as the consumer signals
    it has stopped reading, which `finally` does on any exit including a
    ``close()`` on this generator.
    """
    queue: Queue[object] = Queue(maxsize=max(1, buffer))
    abandoned = Event()

    def pump() -> None:
        try:
            for item in make_iterator():
                while not abandoned.is_set():
                    try:
                        queue.put(item, timeout=_POLL_SECONDS)
                        break
                    except Full:
                        continue
                if abandoned.is_set():
                    return
        except BaseException as error:  # noqa: BLE001 - re-raised in the consumer
            with suppress(Full):
                queue.put(_Failed(error), timeout=_POLL_SECONDS)
        finally:
            with suppress(Full):
                queue.put(_DONE, timeout=_POLL_SECONDS)

    future: Future[None] = _get_executor().submit(pump)
    try:
        while True:
            try:
                item = queue.get(timeout=_POLL_SECONDS)
            except Empty:
                if future.done() and queue.empty():
                    break
                continue
            if item is _DONE:
                break
            if isinstance(item, _Failed):
                raise item.error
            yield item  # type: ignore[misc]
    finally:
        abandoned.set()
        # Drain whatever the producer had already queued, so its last put
        # returns and the MLX thread is free for the next request.
        while not queue.empty():
            queue.get_nowait()
        future.result()


def shutdown_mlx_thread() -> None:
    """Stop the MLX thread. Test-only: the process otherwise keeps it for life."""
    global _executor
    with _executor_lock:
        if _executor is not None:
            _executor.shutdown(wait=True)
            _executor = None
