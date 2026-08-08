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

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock
from typing import TypeVar

_T = TypeVar("_T")

_executor: ThreadPoolExecutor | None = None
_executor_lock = Lock()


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


def shutdown_mlx_thread() -> None:
    """Stop the MLX thread. Test-only: the process otherwise keeps it for life."""
    global _executor
    with _executor_lock:
        if _executor is not None:
            _executor.shutdown(wait=True)
            _executor = None
