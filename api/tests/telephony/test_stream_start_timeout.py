"""Vobiz, Plivo and Twilio calls whose media stream never starts.

The carrier opens the socket on an answered call but never sends ``start``.
The handler must end the call instead of leaving the caller in silence.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import WebSocketDisconnect

from api.services.telephony import stream_start
from api.services.telephony.providers.plivo.provider import PlivoProvider
from api.services.telephony.providers.twilio.provider import TwilioProvider
from api.services.telephony.providers.vobiz.provider import VobizProvider
from api.services.telephony.providers.vobiz.strategies import VobizHangupStrategy

HARD_TIMEOUT_SECONDS = 5
PROVIDERS = "api.services.telephony.providers"
CONNECTED = json.dumps({"event": "connected"})

AUTH = {"auth_id": "id", "auth_token": "token"}
VOBIZ = SimpleNamespace(
    provider=VobizProvider(AUTH),
    strategy=f"{PROVIDERS}.vobiz.strategies.VobizHangupStrategy",
    before_start=[],
    start={"event": "start", "start": {"streamId": "stream-1", "callId": "call-1"}},
    hangup={"call_id": "call-1", **AUTH},
)
PLIVO = SimpleNamespace(
    provider=PlivoProvider(AUTH),
    strategy=f"{PROVIDERS}.plivo.strategies.PlivoHangupStrategy",
    before_start=[],
    start={"event": "start", "start": {"streamId": "stream-1", "callId": "call-1"}},
    hangup={"call_id": "call-1", **AUTH},
)
TWILIO = SimpleNamespace(
    provider=TwilioProvider({"account_sid": "AC1", "auth_token": "token"}),
    strategy=f"{PROVIDERS}.twilio.strategies.TwilioHangupStrategy",
    before_start=[CONNECTED],
    start={"event": "start", "start": {"streamSid": "stream-1", "callSid": "call-1"}},
    hangup={"call_sid": "call-1", "account_sid": "AC1", "auth_token": "token"},
)
CARRIERS = pytest.mark.parametrize(
    "carrier", [VOBIZ, PLIVO, TWILIO], ids=["vobiz", "plivo", "twilio"]
)


class _FakeWebSocket:
    """Yields queued frames; an exception in the queue is raised instead."""

    def __init__(self, frames=()):
        self.frames: asyncio.Queue = asyncio.Queue()
        for frame in frames:
            self.frames.put_nowait(frame)
        self.close = AsyncMock()

    async def receive_text(self) -> str:
        frame = await self.frames.get()
        if isinstance(frame, BaseException):
            raise frame
        return frame


@pytest.fixture(autouse=True)
def fast_timeout(monkeypatch):
    monkeypatch.setattr(stream_start, "STREAM_START_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(stream_start, "CLEANUP_TIMEOUT_SECONDS", 0.2)


async def _handle(carrier, websocket, *, state=None, hangup=None):
    hangup = hangup or AsyncMock(return_value=True)
    if not isinstance(state, (Exception, list)):
        state = [state or ("initialized", {"call_id": "call-1"}, {})]
    run = SimpleNamespace(initial_context={}, gathered_context={"call_id": "call-1"})
    with (
        patch.object(
            stream_start.db_client,
            "get_workflow_run_answer_state",
            AsyncMock(side_effect=state),
        ),
        patch.object(
            stream_start.db_client, "get_workflow_run", AsyncMock(return_value=run)
        ),
        patch(
            "api.services.pipecat.run_pipeline.run_pipeline_telephony",
            new_callable=AsyncMock,
        ) as pipeline,
        patch(f"{carrier.strategy}.execute_hangup", hangup),
        patch("api.services.telephony.stream_start.log_failure") as log_failure,
    ):
        await asyncio.wait_for(
            carrier.provider.handle_websocket(
                websocket, workflow_id=1, organization_id=2, workflow_run_id=3
            ),
            timeout=HARD_TIMEOUT_SECONDS,
        )
    return pipeline, hangup, log_failure


@CARRIERS
@pytest.mark.asyncio
async def test_start_frame_runs_the_pipeline(carrier):
    websocket = _FakeWebSocket([*carrier.before_start, json.dumps(carrier.start)])

    pipeline, hangup, log_failure = await _handle(carrier, websocket)

    pipeline.assert_awaited_once()
    assert pipeline.await_args.kwargs["call_id"] == "call-1"
    hangup.assert_not_awaited()
    log_failure.assert_not_called()


@CARRIERS
@pytest.mark.asyncio
async def test_pipeline_outlives_the_handshake_deadline(carrier):
    websocket = _FakeWebSocket([*carrier.before_start, json.dumps(carrier.start)])
    finished = []

    async def long_call(*_args, **_kwargs):
        await asyncio.sleep(0.5)
        finished.append(True)

    with patch("api.services.pipecat.run_pipeline.run_pipeline_telephony", long_call):
        run = SimpleNamespace(
            initial_context={}, gathered_context={"call_id": "call-1"}
        )
        with patch.object(
            stream_start.db_client, "get_workflow_run", AsyncMock(return_value=run)
        ):
            await asyncio.wait_for(
                carrier.provider.handle_websocket(websocket, 1, 2, 3),
                timeout=HARD_TIMEOUT_SECONDS,
            )

    assert finished == [True]
    websocket.close.assert_not_awaited()


@CARRIERS
@pytest.mark.asyncio
async def test_missing_start_frame_ends_the_call(carrier):
    websocket = _FakeWebSocket(carrier.before_start)

    pipeline, hangup, log_failure = await _handle(carrier, websocket)

    pipeline.assert_not_awaited()
    hangup.assert_awaited_once_with(carrier.hangup)
    websocket.close.assert_awaited_once_with(code=4408, reason="Stream start timeout")
    failure = log_failure.call_args.args[0]
    assert failure.code == "stream-start-timeout"
    assert failure.provider == carrier.provider.PROVIDER_NAME
    assert log_failure.call_args.kwargs["awaiting_frame"] == "start"


@pytest.mark.asyncio
async def test_twilio_without_any_frame_reports_the_connected_frame():
    _, hangup, log_failure = await _handle(TWILIO, _FakeWebSocket())

    hangup.assert_awaited_once()
    assert log_failure.call_args.kwargs["awaiting_frame"] == "connected"


@pytest.mark.asyncio
async def test_twilio_frames_share_one_deadline():
    """A late ``connected`` must not buy ``start`` a second full window."""
    websocket = _FakeWebSocket()
    loop = asyncio.get_running_loop()
    loop.call_later(0.15, websocket.frames.put_nowait, CONNECTED)
    # Inside a window restarted by ``connected``, outside the shared one.
    loop.call_later(0.3, websocket.frames.put_nowait, json.dumps(TWILIO.start))

    pipeline, hangup, _ = await _handle(TWILIO, websocket)

    pipeline.assert_not_awaited()
    hangup.assert_awaited_once()


@CARRIERS
@pytest.mark.parametrize("run_state", ["completed", "running"])
@pytest.mark.asyncio
async def test_call_over_or_on_another_socket_is_not_hung_up(carrier, run_state):
    websocket = _FakeWebSocket(carrier.before_start)

    _, hangup, log_failure = await _handle(
        carrier, websocket, state=(run_state, {"call_id": "call-1"}, {})
    )

    hangup.assert_not_awaited()
    log_failure.assert_not_called()
    websocket.close.assert_awaited_once()


async def _never_returns(_context):
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    "state, hangup",
    [
        (RuntimeError("db down"), None),
        (("initialized", {}, {}), None),
        (None, AsyncMock(return_value=False)),
        (None, AsyncMock(side_effect=RuntimeError("carrier down"))),
        (None, _never_returns),
    ],
    ids=[
        "lookup-fails",
        "no-call-id",
        "hangup-refused",
        "hangup-raises",
        "hangup-stalls",
    ],
)
@pytest.mark.asyncio
async def test_socket_still_closes_when_the_hangup_cannot(state, hangup):
    websocket = _FakeWebSocket()

    _, _, log_failure = await _handle(VOBIZ, websocket, state=state, hangup=hangup)

    log_failure.assert_called_once()
    websocket.close.assert_awaited_once()


@CARRIERS
@pytest.mark.asyncio
async def test_failed_call_lookup_is_retried(carrier):
    websocket = _FakeWebSocket(carrier.before_start)
    state = [RuntimeError("db down"), ("initialized", {"call_id": "call-1"}, {})]

    _, hangup, _ = await _handle(carrier, websocket, state=state)

    hangup.assert_awaited_once_with(carrier.hangup)


@CARRIERS
@pytest.mark.asyncio
async def test_caller_hanging_up_first_is_a_plain_disconnect(carrier):
    websocket = _FakeWebSocket([*carrier.before_start, WebSocketDisconnect(code=1005)])

    with pytest.raises(WebSocketDisconnect):
        await _handle(carrier, websocket)

    websocket.close.assert_not_awaited()


class _Session:
    def __init__(self, status):
        self.status = status
        self.deleted = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def delete(self, endpoint, *, headers):
        self.deleted.append((endpoint, headers))
        return self

    async def text(self):
        return "body"


@pytest.mark.parametrize("status, ok", [(204, True), (404, True), (500, False)])
@pytest.mark.asyncio
async def test_vobiz_hangup_deletes_the_call(status, ok):
    session = _Session(status)
    with patch(
        f"{PROVIDERS}.vobiz.strategies.aiohttp.ClientSession", return_value=session
    ):
        assert await VobizHangupStrategy().execute_hangup(VOBIZ.hangup) is ok

    assert session.deleted == [
        (
            "https://api.vobiz.ai/api/v1/Account/id/Call/call-1/",
            {"X-Auth-ID": "id", "X-Auth-Token": "token"},
        )
    ]
