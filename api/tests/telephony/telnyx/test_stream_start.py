"""The Telnyx media socket's handshake: ``connected``, then ``start``.

Telnyx can open the socket and then never send ``start``. The handler must
give up a few seconds after the call is answered instead of leaving the caller
in silence, and must keep waiting while the call is still ringing.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import WebSocketDisconnect

from api.services.telephony.providers.telnyx import provider as telnyx_provider
from api.services.telephony.providers.telnyx.provider import TelnyxProvider

PROVIDER_MODULE = "api.services.telephony.providers.telnyx.provider"
HARD_TIMEOUT_SECONDS = 5


class _FakeWebSocket:
    """Yields queued frames; an exception in the queue is raised instead."""

    def __init__(self):
        self.frames: asyncio.Queue = asyncio.Queue()
        self.close = AsyncMock()

    async def receive_text(self) -> str:
        frame = await self.frames.get()
        if isinstance(frame, BaseException):
            raise frame
        return frame


def _run(*, answered_seconds_ago: float | None, is_completed: bool = False):
    callbacks = [{"status": "initiated", "timestamp": datetime.now(UTC).isoformat()}]
    if answered_seconds_ago is not None:
        answered_at = datetime.now(UTC) - timedelta(seconds=answered_seconds_ago)
        callbacks.append(
            {"status": "in-progress", "timestamp": answered_at.isoformat()}
        )
    return (
        is_completed,
        {"call_id": "v3:call-1"},
        {"telephony_status_callbacks": callbacks},
    )


def _provider() -> TelnyxProvider:
    return TelnyxProvider({"api_key": "key", "connection_id": "conn"})


@pytest.fixture
def fast_timeouts(monkeypatch):
    monkeypatch.setattr(telnyx_provider, "STREAM_START_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(telnyx_provider, "STREAM_START_POLL_SECONDS", 0.01)


async def _handle(websocket, *, run, hangup=None):
    hangup = hangup or AsyncMock(return_value=True)
    with (
        patch(f"{PROVIDER_MODULE}.db_client") as mock_db,
        patch(
            "api.services.pipecat.run_pipeline.run_pipeline_telephony",
            new_callable=AsyncMock,
        ) as mock_pipeline,
        patch(
            "api.services.telephony.providers.telnyx.strategies."
            "TelnyxHangupStrategy.execute_hangup",
            hangup,
        ),
        patch("api.services.telephony.stream_start.log_failure") as mock_log_failure,
    ):
        mock_db.get_workflow_run_answer_state = AsyncMock(return_value=run)
        await asyncio.wait_for(
            _provider().handle_websocket(
                websocket, workflow_id=1, organization_id=2, workflow_run_id=3
            ),
            timeout=HARD_TIMEOUT_SECONDS,
        )
    return mock_pipeline, hangup, mock_log_failure


@pytest.mark.asyncio
async def test_start_frame_runs_the_pipeline(fast_timeouts):
    websocket = _FakeWebSocket()
    websocket.frames.put_nowait(json.dumps({"event": "connected"}))
    websocket.frames.put_nowait(
        json.dumps(
            {
                "event": "start",
                "stream_id": "stream-1",
                "start": {
                    "call_control_id": "v3:call-1",
                    "media_format": {"encoding": "PCMU"},
                },
            }
        )
    )

    pipeline, hangup, log_failure = await _handle(
        websocket, run=_run(answered_seconds_ago=0)
    )

    pipeline.assert_awaited_once()
    assert pipeline.await_args.kwargs["call_id"] == "v3:call-1"
    assert pipeline.await_args.kwargs["transport_kwargs"]["stream_id"] == "stream-1"
    hangup.assert_not_awaited()
    log_failure.assert_not_called()


@pytest.mark.asyncio
async def test_answered_call_without_start_frame_is_hung_up(fast_timeouts):
    websocket = _FakeWebSocket()
    websocket.frames.put_nowait(json.dumps({"event": "connected"}))

    pipeline, hangup, log_failure = await _handle(
        websocket, run=_run(answered_seconds_ago=30)
    )

    pipeline.assert_not_awaited()
    hangup.assert_awaited_once_with({"call_control_id": "v3:call-1", "api_key": "key"})
    websocket.close.assert_awaited_once_with(code=4408, reason="Stream start timeout")
    failure = log_failure.call_args.args[0]
    assert failure.code == "stream-start-timeout"
    assert log_failure.call_args.kwargs["awaiting_frame"] == "start"


@pytest.mark.asyncio
async def test_answered_call_without_any_frame_is_hung_up(fast_timeouts):
    websocket = _FakeWebSocket()

    pipeline, hangup, log_failure = await _handle(
        websocket, run=_run(answered_seconds_ago=30)
    )

    pipeline.assert_not_awaited()
    hangup.assert_awaited_once()
    assert log_failure.call_args.kwargs["awaiting_frame"] == "connected"


@pytest.mark.asyncio
async def test_ringing_call_keeps_waiting_until_the_socket_closes(fast_timeouts):
    """An unanswered call has no deadline: the socket opens while ringing."""
    websocket = _FakeWebSocket()
    websocket.frames.put_nowait(json.dumps({"event": "connected"}))

    async def close_later():
        # Well past the (patched) timeout, so only "unanswered" keeps it open.
        await asyncio.sleep(0.3)
        websocket.frames.put_nowait(WebSocketDisconnect(code=1005))

    closer = asyncio.create_task(close_later())
    pipeline, hangup, log_failure = await _handle(
        websocket, run=_run(answered_seconds_ago=None)
    )
    await closer

    pipeline.assert_not_awaited()
    hangup.assert_not_awaited()
    log_failure.assert_not_called()
    websocket.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_answer_lookup_never_ends_the_call(fast_timeouts):
    websocket = _FakeWebSocket()
    websocket.frames.put_nowait(json.dumps({"event": "connected"}))

    async def close_later():
        await asyncio.sleep(0.2)
        websocket.frames.put_nowait(WebSocketDisconnect(code=1005))

    closer = asyncio.create_task(close_later())
    with (
        patch(f"{PROVIDER_MODULE}.db_client") as mock_db,
        patch(
            "api.services.telephony.providers.telnyx.strategies."
            "TelnyxHangupStrategy.execute_hangup",
            new_callable=AsyncMock,
        ) as hangup,
    ):
        mock_db.get_workflow_run_answer_state = AsyncMock(
            side_effect=RuntimeError("db down")
        )
        await asyncio.wait_for(
            _provider().handle_websocket(
                websocket, workflow_id=1, organization_id=2, workflow_run_id=3
            ),
            timeout=HARD_TIMEOUT_SECONDS,
        )
    await closer

    hangup.assert_not_awaited()


@pytest.mark.asyncio
async def test_call_that_already_ended_is_not_hung_up(fast_timeouts):
    """Once the hangup callback has closed the run there is nothing to end;
    Telnyx closes the socket itself."""
    websocket = _FakeWebSocket()
    websocket.frames.put_nowait(json.dumps({"event": "connected"}))

    async def close_later():
        await asyncio.sleep(0.2)
        websocket.frames.put_nowait(WebSocketDisconnect(code=1005))

    closer = asyncio.create_task(close_later())
    pipeline, hangup, log_failure = await _handle(
        websocket, run=_run(answered_seconds_ago=30, is_completed=True)
    )
    await closer

    pipeline.assert_not_awaited()
    hangup.assert_not_awaited()
    log_failure.assert_not_called()


@pytest.mark.asyncio
async def test_frame_that_lands_during_the_answer_lookup_is_kept(fast_timeouts):
    """A slow lookup can outlast the deadline; a frame received meanwhile wins."""
    websocket = _FakeWebSocket()
    start_frame = json.dumps(
        {
            "event": "start",
            "stream_id": "stream-1",
            "start": {"call_control_id": "v3:call-1"},
        }
    )

    async def slow_lookup(_run_id):
        websocket.frames.put_nowait(start_frame)
        await asyncio.sleep(0.1)  # past the patched deadline
        return _run(answered_seconds_ago=30)

    with patch(f"{PROVIDER_MODULE}.db_client") as mock_db:
        mock_db.get_workflow_run_answer_state = slow_lookup
        frame = await asyncio.wait_for(
            _provider()._receive_before_stream_start(
                websocket,
                3,
                opened_at=telnyx_provider.time.monotonic() - 30,
                awaiting="start",
            ),
            timeout=HARD_TIMEOUT_SECONDS,
        )

    assert frame == start_frame
