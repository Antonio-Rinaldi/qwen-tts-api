"""Per-provider model-cache mixin.

Post-S-008: when the lifespan attaches a shared :class:`LRUModelCache` via
:meth:`attach_model_cache`, ``_get_model`` and ``preload`` route through it,
so all providers share one bounded cache keyed by ``(provider, model_id)``
(FR-CA-01..04). When no cache is attached (legacy / bare-instance unit
tests) the class falls back to its original unbounded per-provider dict so
existing provider tests that construct a provider directly continue to work.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from threading import Lock
from typing import Any, TypeVar

from llm_tts_api.errors import invalid_request
from llm_tts_api.services.model_cache import LRUModelCache
from llm_tts_api.services.tts_providers.base import SynthesisRequest
from llm_tts_api.services.tts_providers.mlx_thread import (
    iterate_on_mlx_thread,
    run_on_mlx_thread,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class CachedModelProvider:
    """Shared cache/lock lifecycle for lazily-loaded provider models."""

    provider_name: str = ""

    #: Whether this backend's models may only be used from the thread that
    #: loaded them.
    #:
    #: True for anything on mlx-audio: such a model captures per-thread state
    #: when it loads, and any other thread raises ``RuntimeError: There is no
    #: Stream(gpu, 0) in current thread``. Synthesis arrives on whichever worker
    #: ``anyio.to_thread`` had free and a preload arrives on the main thread, so
    #: without this the two disagree sooner or later — measured, and not fixable
    #: by setting the default device or stream on the calling thread.
    #:
    #: False for a provider that only talks to a remote server: pinning that to
    #: one thread would serialise its requests for nothing.
    models_are_thread_bound: bool = False

    def __init__(self) -> None:
        """Initialize legacy cache + per-model locks."""
        # Legacy unbounded cache: only used when no LRU cache is attached.
        # Test contexts that instantiate the provider directly rely on it.
        self._model_cache: dict[str, object] = {}
        self._model_locks: dict[str, Lock] = {}
        self._cache_lock = Lock()

        # S-008 shared cache + allow-list (populated by attach_model_cache).
        self._shared_cache: LRUModelCache | None = None
        self._allowed_models: frozenset[str] = frozenset()

    # -- S-008 wiring ---------------------------------------------------

    def attach_model_cache(self, cache: LRUModelCache, allowed_models: Iterable[str] = ()) -> None:
        """Bind the process-wide LRU model cache and this provider's allow-list.

        The allow-list seeds the pre-eviction validator (FR-CA-03): requests
        for models outside it are rejected BEFORE the current cache entry is
        touched. An empty allow-list disables the check (useful when a provider
        cannot enumerate its valid model ids ahead of time).
        """
        self._shared_cache = cache
        self._allowed_models = frozenset(allowed_models)

    def _validate_model(self, model_name: str) -> None:
        """Reject unknown model ids before any cache mutation (FR-CA-03)."""
        if self._allowed_models and model_name not in self._allowed_models:
            raise invalid_request(
                f"model '{model_name}' is not allowed for provider "
                f"'{self.provider_name or type(self).__name__}'",
                param="model",
                code="unknown_model",
            )

    def _unload_model(self, model: object) -> None:
        """Provider-defined teardown invoked on eviction (FR-CA-02).

        Default: call ``model.unload()`` if the loaded object exposes one; the
        in-tree providers do not, so the entry is simply dropped and reclaimed
        by CPython refcounting once the in-flight request returns its
        reference. Subclasses may override for backend-specific teardown.
        """
        unload = getattr(model, "unload", None)
        if callable(unload):
            try:
                unload()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Provider %r unload() raised; continuing eviction",
                    self.provider_name,
                    exc_info=True,
                )

    # -- legacy lock plumbing ------------------------------------------

    def _get_model_lock(self, model_name: str) -> Lock:
        """Return a per-model lock used to serialize model generation calls."""
        with self._cache_lock:
            model_lock = self._model_locks.get(model_name)
            if model_lock is None:
                model_lock = Lock()
                self._model_locks[model_name] = model_lock
            return model_lock

    def _load_model(self, model_name: str) -> Any:
        """Load a model instance from the concrete provider implementation."""
        raise NotImplementedError

    def _run_bound(self, work: Callable[[], _T]) -> _T:
        """Run ``work`` where this backend's models are allowed to be touched.

        The MLX thread when :attr:`models_are_thread_bound`, and right here
        otherwise. Providers call this around generation; the base already
        calls it around the load, so the two agree by construction rather than
        by every provider remembering.
        """
        if not self.models_are_thread_bound:
            return work()
        return run_on_mlx_thread(work)

    def _iterate_bound(self, make_iterator: Callable[[], Iterator[_T]]) -> Iterator[_T]:
        """The same, for work that produces its result in pieces.

        :meth:`_run_bound` returns one value; a streaming generation hands over
        many, and on a thread-bound backend they have to cross a thread on the
        way out. Providers that stream call this instead.
        """
        if not self.models_are_thread_bound:
            return make_iterator()
        return iterate_on_mlx_thread(make_iterator)

    def synthesize_chunks_stream(self, request: SynthesisRequest) -> Iterator[bytes]:
        """Whole chunks, one at a time — the answer for a backend that cannot
        decode incrementally.

        Not a degraded mode so much as the coarsest grain of the same thing:
        the caller gets pieces as they finish either way, and only the size of
        a piece differs. A provider that CAN decode incrementally overrides
        this; nothing else has to change for it to be consumed.
        """
        return iter(self.synthesize_chunks(request))

    def synthesize_chunks(self, request: SynthesisRequest) -> list[bytes]:
        """Generate one WAV payload per input chunk."""
        raise NotImplementedError

    # -- public retrieval ----------------------------------------------

    def _get_model(self, model_name: str) -> Any:
        """Return a cached model or load it.

        When :meth:`attach_model_cache` has been called, retrieval goes
        through the shared LRU (which handles validation, eviction, and
        unload callbacks). Without a shared cache, retain the original
        unbounded-dict behavior so bare-instance unit tests still pass.
        """
        if self._shared_cache is not None:
            return self._shared_cache.get_or_load(
                provider=self.provider_name,
                model_id=model_name,
                loader=lambda: self._run_bound(lambda: self._load_model(model_name)),
                validator=lambda: self._validate_model(model_name),
                unloader=self._unload_model,
            )

        with self._cache_lock:
            cached_model = self._model_cache.get(model_name)
        if cached_model is not None:
            return cached_model

        loaded_model = self._run_bound(lambda: self._load_model(model_name))

        with self._cache_lock:
            existing_model = self._model_cache.get(model_name)
            if existing_model is not None:
                return existing_model
            self._model_cache[model_name] = loaded_model
            self._model_locks.setdefault(model_name, Lock())
            return loaded_model

    def preload(self, model_name: str) -> None:
        """Warm up the cache for one model name during startup."""
        self._get_model(model_name)
