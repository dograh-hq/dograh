"""Third-party SDK calls must not occupy the executor that resolves hostnames."""

import asyncio
import contextvars
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor

import pytest

from api.services.integrations import blocking_calls
from api.services.integrations.blocking_calls import run_integration_call

_marker = contextvars.ContextVar("marker", default=None)


@pytest.mark.asyncio
async def test_returns_result_and_raises_errors_on_a_daemon_thread():
    def describe(value, *, suffix):
        thread = threading.current_thread()
        return value + suffix, thread.daemon, thread.name

    assert await asyncio.wait_for(
        run_integration_call(describe, "ok", suffix="!"), timeout=5
    ) == ("ok!", True, "integration-call")

    def fail():
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await asyncio.wait_for(run_integration_call(fail), timeout=5)


@pytest.mark.asyncio
async def test_copies_context_variables():
    _marker.set("run-1")
    assert await asyncio.wait_for(run_integration_call(_marker.get), timeout=5) == (
        "run-1"
    )


def test_stuck_calls_leave_hostname_resolution_working():
    """A stuck SDK call must not hold the executor that resolves hostnames.

    The loop's default executor gets a single thread, so one stuck call routed
    through it (as ``asyncio.to_thread`` would) blocks every new connection.
    """
    release = threading.Event()

    def stuck():
        release.wait(10)

    async def scenario():
        calls = [asyncio.create_task(run_integration_call(stuck)) for _ in range(3)]
        await asyncio.sleep(0.1)
        await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo("localhost", 80), timeout=5
        )
        release.set()
        await asyncio.wait_for(asyncio.gather(*calls), timeout=5)

    loop = asyncio.new_event_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    try:
        loop.run_until_complete(scenario())
    finally:
        release.set()
        loop.close()
        executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_cancelled_caller_keeps_slot_until_thread_finishes(monkeypatch):
    # The test loop is session-scoped: start from fresh slots at the new cap.
    monkeypatch.setattr(blocking_calls, "_slots", weakref.WeakKeyDictionary())
    monkeypatch.setattr(blocking_calls, "MAX_CONCURRENT_INTEGRATION_CALLS", 1)
    release = threading.Event()
    started = []

    def stuck(index):
        started.append(index)
        release.wait(5)
        return index

    first = asyncio.create_task(run_integration_call(stuck, 0))
    await asyncio.sleep(0.1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    # The abandoned thread still runs, so no second thread may start yet.
    second = asyncio.create_task(run_integration_call(stuck, 1))
    await asyncio.sleep(0.1)
    assert started == [0]
    release.set()
    assert await asyncio.wait_for(second, timeout=5) == 1
    assert started == [0, 1]


@pytest.mark.asyncio
async def test_waiting_for_a_slot_is_bounded(monkeypatch):
    """Behind stuck calls, a new call fails clearly instead of waiting silently
    until its job's deadline."""
    monkeypatch.setattr(blocking_calls, "_slots", weakref.WeakKeyDictionary())
    monkeypatch.setattr(blocking_calls, "MAX_CONCURRENT_INTEGRATION_CALLS", 1)
    monkeypatch.setattr(blocking_calls, "SLOT_WAIT_TIMEOUT_SECONDS", 0.2)
    release = threading.Event()
    stuck = asyncio.create_task(run_integration_call(release.wait, 5))
    try:
        await asyncio.sleep(0.05)
        with pytest.raises(TimeoutError, match="No integration call slot"):
            await asyncio.wait_for(run_integration_call(lambda: "late"), timeout=5)
    finally:
        release.set()
    assert await asyncio.wait_for(stuck, timeout=5) is True
    # The slot is free again once the stuck call's thread returns.
    assert await asyncio.wait_for(run_integration_call(lambda: "ok"), timeout=5) == (
        "ok"
    )
