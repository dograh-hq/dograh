"""Inbound websocket route tests for Pulse."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.services.telephony.providers.pulse import routes as routes_mod

ROUTES = "api.services.telephony.providers.pulse.routes"

START_MSG = {
    "event": "start",
    "call_direction": "Inbound",
    "stream_sid": "stream-1",
    "start": {
        "stream_sid": "stream-1",
        "call_sid": "pulse-call-1",
        "account_sid": "",
        "from": "9042155607",
        "to": "1600118016",
        "custom_parameters": {},
        "media_format": {"encoding": "audio/x-l16", "sample_rate": 8000},
    },
}


class FakeWebSocket:
    def __init__(self, messages):
        self._messages = [json.dumps(m) for m in messages]
        self.accepted = False
        self.closed = None

    async def accept(self):
        self.accepted = True

    async def receive_text(self):
        return self._messages.pop(0)

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)


def _config():
    return SimpleNamespace(id=11, organization_id=5, credentials={})


def _phone(workflow_id=99):
    return SimpleNamespace(
        id=21, address="+911600118016", inbound_workflow_id=workflow_id
    )


@pytest.fixture
def mocks():
    db = MagicMock()
    db.find_inbound_route_by_account = AsyncMock(return_value=(_config(), _phone()))
    db.get_workflow = AsyncMock(return_value=SimpleNamespace(id=99, user_id=7))
    concurrency = MagicMock()
    concurrency.acquire_org_slot = AsyncMock(return_value="slot")
    concurrency.bind_workflow_run = AsyncMock()
    concurrency.release_slot = AsyncMock()
    concurrency.release_workflow_run_slot = AsyncMock()
    provider = MagicMock()
    provider.run_stream = AsyncMock()
    with (
        patch(f"{ROUTES}.db_client", db),
        patch(f"{ROUTES}.call_concurrency", concurrency),
        patch(
            f"{ROUTES}.authorize_workflow_run_start",
            AsyncMock(return_value=SimpleNamespace(has_quota=True, error_message=None)),
        ) as quota,
        patch(
            f"{ROUTES}.get_telephony_provider_by_id", AsyncMock(return_value=provider)
        ),
        patch(f"{ROUTES}.mark_workflow_run_failed", AsyncMock()) as mark_failed,
        patch(
            "api.routes.telephony._create_inbound_workflow_run",
            AsyncMock(return_value=1234),
        ) as create_run,
    ):
        yield SimpleNamespace(
            db=db,
            concurrency=concurrency,
            quota=quota,
            provider=provider,
            mark_failed=mark_failed,
            create_run=create_run,
        )


async def test_inbound_call_creates_run_and_starts_pipeline(mocks):
    ws = FakeWebSocket([{"event": "connected"}, START_MSG])
    await routes_mod.pulse_inbound_websocket(ws, "tok123")

    assert ws.accepted and ws.closed is None
    lookup = mocks.db.find_inbound_route_by_account.call_args.kwargs
    assert lookup["account_id_field"] == "inbound_ws_token"
    assert lookup["account_id"] == "tok123"
    assert lookup["to_number"] == "1600118016"
    # The URL token is a credential: the lookup must not log it in clear.
    assert lookup["account_id_is_secret"] is True

    args, kwargs = mocks.create_run.call_args
    normalized = args[4]
    assert args[:4] == (99, 7, 5, "pulse")
    assert normalized.from_number == "9042155607"
    assert normalized.to_number == "1600118016"
    assert kwargs == {"telephony_configuration_id": 11, "from_phone_number_id": 21}

    mocks.concurrency.bind_workflow_run.assert_awaited_once_with("slot", 1234)
    stream = mocks.provider.run_stream.call_args.kwargs
    assert stream["workflow_run_id"] == 1234
    assert stream["stream_sid"] == "stream-1"
    assert stream["call_sid"] == "pulse-call-1"


async def test_falls_back_to_from_number_and_reorients(mocks):
    mocks.db.find_inbound_route_by_account.side_effect = [
        None,
        (_config(), _phone()),
    ]
    flipped = {
        **START_MSG,
        "start": {**START_MSG["start"], "from": "1600118016", "to": "9042155607"},
    }
    ws = FakeWebSocket([{"event": "connected"}, flipped])
    await routes_mod.pulse_inbound_websocket(ws, "tok123")

    normalized = mocks.create_run.call_args.args[4]
    assert normalized.to_number == "1600118016"
    assert normalized.from_number == "9042155607"


async def test_unknown_token_is_rejected_without_creating_run(mocks):
    mocks.db.find_inbound_route_by_account.return_value = None
    ws = FakeWebSocket([{"event": "connected"}, START_MSG])
    await routes_mod.pulse_inbound_websocket(ws, "wrong")

    assert ws.closed[0] == 4404
    mocks.create_run.assert_not_called()
    mocks.concurrency.acquire_org_slot.assert_not_called()


async def test_number_without_workflow_is_rejected(mocks):
    mocks.db.find_inbound_route_by_account.return_value = (_config(), _phone(None))
    ws = FakeWebSocket([{"event": "connected"}, START_MSG])
    await routes_mod.pulse_inbound_websocket(ws, "tok123")
    assert ws.closed == (4404, "No inbound workflow assigned")
    mocks.create_run.assert_not_called()


async def test_quota_exceeded_fails_run_and_releases_slot(mocks):
    mocks.quota.return_value = SimpleNamespace(
        has_quota=False, error_message="no quota"
    )
    ws = FakeWebSocket([{"event": "connected"}, START_MSG])
    await routes_mod.pulse_inbound_websocket(ws, "tok123")

    assert ws.closed[0] == 4402
    mocks.mark_failed.assert_awaited_once_with(1234, "no quota")
    mocks.concurrency.release_workflow_run_slot.assert_awaited_once_with(1234)
    mocks.provider.run_stream.assert_not_called()


async def test_bad_handshake_closes_socket(mocks):
    ws = FakeWebSocket([{"event": "media"}])
    await routes_mod.pulse_inbound_websocket(ws, "tok123")
    assert ws.closed[0] == 4400
    mocks.db.find_inbound_route_by_account.assert_not_called()


async def test_pipeline_error_fails_run_and_releases_slot(mocks):
    mocks.provider.run_stream.side_effect = ValueError("Unsupported model")
    ws = FakeWebSocket([{"event": "connected"}, START_MSG])
    await routes_mod.pulse_inbound_websocket(ws, "tok123")

    assert ws.closed == (1011, "Internal server error")
    mocks.mark_failed.assert_awaited_once()
    run_id, message = mocks.mark_failed.call_args.args
    assert run_id == 1234 and "Unsupported model" in message
    mocks.concurrency.release_workflow_run_slot.assert_awaited_once_with(1234)


async def test_caller_hangup_is_not_a_failure(mocks):
    from starlette.websockets import WebSocketDisconnect

    mocks.provider.run_stream.side_effect = WebSocketDisconnect(code=1000)
    ws = FakeWebSocket([{"event": "connected"}, START_MSG])
    await routes_mod.pulse_inbound_websocket(ws, "tok123")

    mocks.mark_failed.assert_not_called()
    assert ws.closed is None


def test_mask_secret_keeps_only_a_prefix():
    from api.db.telephony_phone_number_client import _mask_secret

    token = "9iGiAbCdEfGhIjKlMnOp"
    masked = _mask_secret(token)
    assert masked == "'9iGi…'" and token not in masked
    assert _mask_secret("short") == "'…'"
