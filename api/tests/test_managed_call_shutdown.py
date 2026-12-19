import asyncio

import pytest

from api.tasks import managed_calls


@pytest.mark.asyncio
async def test_chat_and_managed_call_shutdown_share_a_window(monkeypatch):
    from api.app import _finish_pending_work
    from api.services.workflow import text_chat_stream

    chat_started = asyncio.Event()
    drain_started = asyncio.Event()

    async def finish_chat():
        chat_started.set()
        await drain_started.wait()

    async def drain():
        drain_started.set()
        await chat_started.wait()

    monkeypatch.setattr(
        text_chat_stream, "finish_streaming_text_chat_turns", finish_chat
    )
    monkeypatch.setattr(managed_calls, "drain_managed_call_enqueues", drain)
    await asyncio.wait_for(_finish_pending_work(), timeout=1)


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_indefinitely_for_redis_cleanup(monkeypatch):
    cleaning_up = asyncio.Event()
    release = asyncio.Event()
    started = asyncio.Event()

    async def stalled():
        started.set()
        try:
            await release.wait()
        finally:
            cleaning_up.set()
            await release.wait()

    task = asyncio.create_task(stalled())
    monkeypatch.setattr(managed_calls, "_pending", {"call": task})
    monkeypatch.setattr(managed_calls, "SHUTDOWN_DRAIN_SECONDS", 0)
    monkeypatch.setattr(managed_calls, "SHUTDOWN_CANCEL_SECONDS", 0.01)
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(managed_calls.drain_managed_call_enqueues(), timeout=1)
        assert cleaning_up.is_set()
        assert not task.done()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=1)


@pytest.mark.asyncio
async def test_enqueue_gets_full_ten_seconds_before_cancellation(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    task = Mock()
    wait = AsyncMock(side_effect=[(set(), {task}), ({task}, set())])
    monkeypatch.setattr(managed_calls, "_pending", {"call": task})
    monkeypatch.setattr(managed_calls.asyncio, "wait", wait)

    await managed_calls.drain_managed_call_enqueues()

    assert [call.kwargs["timeout"] for call in wait.await_args_list] == [10, 1]
    task.cancel.assert_called_once_with()
