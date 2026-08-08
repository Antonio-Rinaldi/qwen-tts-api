"""An mlx-audio model may only be used from the thread that loaded it.

Found by running the server: every cloned-voice request answered 500 with
``RuntimeError: There is no Stream(gpu, 0) in current thread``. The model is
loaded during startup on the main thread and synthesis runs through
``anyio.to_thread.run_sync``, which is always a different one.

It is not the ambient stream — setting ``mx.set_default_device`` or
``mx.set_default_stream`` on the calling thread was measured and changes
nothing. The captured state lives inside the model, so the only fix is to load
and generate on the same thread.

These tests use a fake model that records the thread it was touched from, so
they pin the affinity without needing Metal, a model download, or an Apple
Silicon host.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from llm_tts_api.services.tts_providers.cached_model_provider import CachedModelProvider
from llm_tts_api.services.tts_providers.mlx_audio_provider import MLXAudioTTSProvider
from llm_tts_api.services.tts_providers.mlx_thread import (
    run_on_mlx_thread,
    shutdown_mlx_thread,
)
from llm_tts_api.services.tts_providers.voxtral_provider import VoxtralTTSProvider


@pytest.fixture(autouse=True)
def _fresh_mlx_thread() -> Any:
    shutdown_mlx_thread()
    yield
    shutdown_mlx_thread()


class _ThreadRecordingModel:
    """Records which thread each call arrived on, and refuses foreign ones."""

    def __init__(self, home: int) -> None:
        self.home = home
        self.calls: list[int] = []

    def generate(self, **kwargs: Any) -> list[Any]:
        current = threading.get_ident()
        self.calls.append(current)
        if current != self.home:
            raise RuntimeError("There is no Stream(gpu, 0) in current thread.")
        return []


def test_work_runs_on_one_thread_that_is_not_the_caller() -> None:
    caller = threading.get_ident()

    first = run_on_mlx_thread(threading.get_ident)
    second = run_on_mlx_thread(threading.get_ident)

    assert first == second, "every call must land on the same thread"
    assert first != caller, "the MLX thread is dedicated, not the calling one"


def test_the_same_thread_is_used_from_different_callers() -> None:
    # anyio hands each request whichever pool thread is free; the MLX thread
    # underneath must not follow it around.
    seen: list[int] = []
    threads = [
        threading.Thread(target=lambda: seen.append(run_on_mlx_thread(threading.get_ident)))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(set(seen)) == 1


def test_an_error_reaches_the_caller_unchanged() -> None:
    def explode() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        run_on_mlx_thread(explode)


def test_generation_happens_where_the_model_was_loaded() -> None:
    # The whole point: load and generate agree on a thread, whoever asked.
    home = run_on_mlx_thread(threading.get_ident)
    model = _ThreadRecordingModel(home=home)

    MLXAudioTTSProvider()._generate(model, {"text": "hello"})

    assert model.calls == [home]


def test_generation_from_a_worker_thread_still_lands_on_the_mlx_thread() -> None:
    home = run_on_mlx_thread(threading.get_ident)
    model = _ThreadRecordingModel(home=home)
    failure: list[BaseException] = []

    def call_from_worker() -> None:
        try:
            MLXAudioTTSProvider()._generate(model, {"text": "hello"})
        except BaseException as exc:  # noqa: BLE001
            failure.append(exc)

    worker = threading.Thread(target=call_from_worker)
    worker.start()
    worker.join()

    assert not failure, f"generation escaped the MLX thread: {failure}"
    assert model.calls == [home]


class _RecordingProvider(CachedModelProvider):
    """A provider whose model refuses any thread but the one that loaded it."""

    provider_name = "recording"
    models_are_thread_bound = True

    def __init__(self) -> None:
        super().__init__()
        self.load_threads: list[int] = []

    def _load_model(self, model_name: str) -> Any:
        self.load_threads.append(threading.get_ident())
        return _ThreadRecordingModel(home=threading.get_ident())


def test_the_base_loads_a_thread_bound_model_on_the_mlx_thread() -> None:
    # The load is half the contract: a model loaded on a request's worker is a
    # model the NEXT request cannot use.
    provider = _RecordingProvider()

    model = provider._get_model("m")

    assert provider.load_threads == [run_on_mlx_thread(threading.get_ident)]
    assert model.home == provider.load_threads[0]


def test_a_provider_that_is_not_thread_bound_loads_where_it_was_called() -> None:
    # vllm-omni talks to a remote server; pinning it to one thread would
    # serialise requests for no reason.

    class _Free(_RecordingProvider):
        provider_name = "free"
        models_are_thread_bound = False

    provider = _Free()
    provider._get_model("m")

    assert provider.load_threads == [threading.get_ident()]


@pytest.mark.parametrize(
    "provider_class",
    [MLXAudioTTSProvider, VoxtralTTSProvider],
    ids=["mlx_audio", "voxtral"],
)
def test_every_mlx_backed_provider_declares_its_models_thread_bound(
    provider_class: type[CachedModelProvider],
) -> None:
    # voxtral loads mlx-audio models exactly as mlx_audio does, so it is one
    # TTS_PRELOAD_MODELS away from the identical 500.
    assert provider_class.models_are_thread_bound is True


@pytest.mark.parametrize(
    "provider_class",
    [MLXAudioTTSProvider, VoxtralTTSProvider],
    ids=["mlx_audio", "voxtral"],
)
def test_generation_lands_on_the_mlx_thread_for_every_mlx_provider(
    provider_class: type[CachedModelProvider],
) -> None:
    home = run_on_mlx_thread(threading.get_ident)
    model = _ThreadRecordingModel(home=home)
    provider = provider_class()
    failure: list[BaseException] = []

    def call_from_worker() -> None:
        try:
            provider._run_bound(lambda: list(model.generate(text="hello")))
        except BaseException as exc:  # noqa: BLE001
            failure.append(exc)

    worker = threading.Thread(target=call_from_worker)
    worker.start()
    worker.join()

    assert not failure, f"generation escaped the MLX thread: {failure}"
    assert model.calls == [home]
