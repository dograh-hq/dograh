"""Regression tests for Cloudonix CDR webhook handling.

The Cloudonix CDR webhook must safely parse
arbitrary external JSON. A partial / malformed payload (missing ``session``,
or a ``null`` ``session`` / ``disposition``) must produce a graceful error
response, not an unhandled ``AttributeError`` (HTTP 500).
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.requests import Request

from api.enums import TelephonyCallStatus
from api.services.telephony.providers.cloudonix.provider import CloudonixProvider
from api.services.telephony.providers.cloudonix.routes import handle_cloudonix_cdr


def _json_request(body: bytes) -> Request:
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "server": ("example.test", 443),
            "path": "/api/v1/telephony/cloudonix/cdr",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        },
        receive,
    )


class _FakeWebSocket:
    def __init__(self, *messages: str):
        self.receive_text = AsyncMock(side_effect=messages)
        self.close = AsyncMock()


@pytest.mark.asyncio
async def test_agent_stream_reads_call_metadata_from_start_message():
    """Cloudonix agent-stream uses start metadata, not call query params."""
    websocket = _FakeWebSocket(
        json.dumps({"event": "connected"}),
        json.dumps(
            {
                "event": "start",
                "start": {
                    "streamSid": "stream-123",
                    "callSid": "call-123",
                    "session": "session-123",
                    "accountSid": "acme",
                    "from": "+15551230001",
                    "to": "+15551230002",
                    "context": "inbound",
                    "tracks": ["inbound"],
                    "mediaFormat": {
                        "encoding": "audio/x-mulaw",
                        "sampleRate": 8000,
                        "channels": 1,
                    },
                },
            }
        ),
    )
    config = SimpleNamespace(
        id=7,
        credentials={
            "domain_id": "acme.cloudonix.net",
            "bearer_token": "secret-token",
        },
    )
    with (
        patch.object(
            CloudonixProvider, "_find_config_by_domain", AsyncMock(return_value=config)
        ) as lookup,
        patch.object(
            CloudonixProvider, "_validate_session", AsyncMock(return_value=True)
        ) as validate,
    ):
        stream = await CloudonixProvider.prepare_agent_stream(websocket, 44, {})
    assert stream is not None
    lookup.assert_awaited_once_with(44, "acme.cloudonix.net")
    validate.assert_awaited_once_with(
        "acme.cloudonix.net", "session-123", "secret-token"
    )
    from api.services.telephony.base import VerifiedAgentStream

    assert stream == VerifiedAgentStream(
        call_id="session-123",
        transport_kwargs=stream.transport_kwargs,
        initial_context={
            "caller_number": "+15551230001",
            "called_number": "+15551230002",
            "direction": "inbound",
            "cloudonix_context": "inbound",
            "telephony_configuration_id": 7,
        },
        gathered_context={
            "call_id": "session-123",
            "cloudonix_call_sid": "call-123",
            "cloudonix_stream_sid": "stream-123",
        },
        logs={
            "inbound_webhook": {
                "domain": "acme.cloudonix.net",
                "session": "session-123",
                "callSid": "call-123",
                "streamSid": "stream-123",
                "from": "+15551230001",
                "to": "+15551230002",
                "context": "inbound",
                "tracks": ["inbound"],
                "mediaFormat": {
                    "encoding": "audio/x-mulaw",
                    "sampleRate": 8000,
                    "channels": 1,
                },
            },
        },
    )
    assert stream.transport_kwargs == {
        "call_id": "session-123",
        "stream_sid": "stream-123",
        "bearer_token": "secret-token",
        "domain_id": "acme.cloudonix.net",
    }
    websocket.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_cdr_route_handles_payload_without_session():
    """A CDR payload missing the ``session`` object returns a graceful error
    instead of raising ``AttributeError`` on ``None.get("token")``."""
    request = _json_request(b'{"domain": "acme.cloudonix.io", "disposition": "ANSWER"}')

    with patch(
        "api.services.telephony.webhooks.db_client.get_telephony_webhook_run"
    ) as lookup:
        result = await handle_cloudonix_cdr(request)
        lookup.assert_not_awaited()

    assert result == {"status": "error", "message": "Missing call_id field"}


@pytest.mark.asyncio
async def test_cdr_route_handles_null_session():
    """A CDR payload with an explicit ``null`` session is handled gracefully."""
    request = _json_request(b'{"domain": "acme.cloudonix.io", "session": null}')

    with patch(
        "api.services.telephony.webhooks.db_client.get_telephony_webhook_run"
    ) as lookup:
        result = await handle_cloudonix_cdr(request)
        lookup.assert_not_awaited()

    assert result == {"status": "error", "message": "Missing call_id field"}


@pytest.mark.asyncio
async def test_cdr_route_handles_string_session():
    """A CDR payload with a non-object session is handled gracefully."""
    request = _json_request(b'{"domain": "acme.cloudonix.io", "session": "abc"}')

    with patch(
        "api.services.telephony.webhooks.db_client.get_telephony_webhook_run"
    ) as lookup:
        result = await handle_cloudonix_cdr(request)
        lookup.assert_not_awaited()

    assert result == {"status": "error", "message": "Missing call_id field"}


def test_parse_cloudonix_cdr_tolerates_missing_session_and_disposition():
    """Cloudonix CDR parsing must not crash on a partial payload."""
    # Missing both session and disposition.
    req = CloudonixProvider.parse_cdr_status_callback({"domain": "acme.cloudonix.io"})
    assert req["call_id"] == ""
    assert req["status"] == ""

    # Explicit null values.
    req = CloudonixProvider.parse_cdr_status_callback(
        {"session": None, "disposition": None}
    )
    assert req["call_id"] == ""
    assert req["status"] == ""


def test_parse_cloudonix_cdr_tolerates_string_session():
    """Cloudonix CDR parsing treats a non-object session as missing call_id."""
    req = CloudonixProvider.parse_cdr_status_callback(
        {"session": "abc", "disposition": "ANSWER"}
    )
    assert req["call_id"] == ""
    assert req["status"] == TelephonyCallStatus.COMPLETED


def test_parse_cloudonix_cdr_maps_disposition_and_session_token():
    """Normal, well-formed CDR payloads still map correctly."""
    req = CloudonixProvider.parse_cdr_status_callback(
        {
            "session": {"token": "abc123"},
            "disposition": "BUSY",
            "from": "+15551230001",
            "to": "+15551230002",
            "billsec": 12,
        }
    )
    assert req["call_id"] == "abc123"
    assert req["status"] == TelephonyCallStatus.BUSY
    assert req["duration"] == "12"


def test_parse_cloudonix_cdr_preserves_zero_billsec():
    """A zero billed duration must not fall back to total call duration."""
    req = CloudonixProvider.parse_cdr_status_callback(
        {
            "session": {"token": "abc123"},
            "disposition": "ANSWER",
            "billsec": 0,
            "duration": 42,
        }
    )

    assert req["duration"] == "0"


@pytest.mark.asyncio
async def test_agent_stream_handshake_timeout_closes_socket(monkeypatch):
    """An idle connection must time out even before reserving a call slot."""
    import asyncio

    from api.services.telephony.providers.cloudonix import provider as provider_module

    monkeypatch.setattr(provider_module, "AGENT_STREAM_HANDSHAKE_TIMEOUT_S", 0.05)
    provider = CloudonixProvider({})

    async def never_returns():
        await asyncio.Event().wait()

    websocket = SimpleNamespace(receive_text=never_returns, close=AsyncMock())

    await asyncio.wait_for(
        provider.prepare_agent_stream(websocket, 1, {}),
        timeout=5,
    )

    websocket.close.assert_awaited_once_with(code=4408, reason="Handshake timeout")


async def test_unverified_session_never_returns_a_pipeline(monkeypatch):
    websocket = _FakeWebSocket(
        json.dumps({"event": "connected"}),
        json.dumps(
            {
                "event": "start",
                "start": {
                    "streamSid": "stream",
                    "callSid": "call",
                    "session": "expired",
                    "accountSid": "acme",
                },
            }
        ),
    )
    config = SimpleNamespace(id=7, credentials={"bearer_token": "stored"})
    monkeypatch.setattr(
        CloudonixProvider, "_find_config_by_domain", AsyncMock(return_value=config)
    )
    validate = AsyncMock(return_value=False)
    monkeypatch.setattr(CloudonixProvider, "_validate_session", validate)
    assert await CloudonixProvider.prepare_agent_stream(websocket, 44, {}) is None
    validate.assert_awaited_once_with("acme.cloudonix.net", "expired", "stored")
    websocket.close.assert_awaited_once_with(
        code=4400, reason="Cloudonix session validation failed"
    )


@pytest.mark.parametrize("first,account", [([], "acme"), ({"event": "connected"}, 42)])
async def test_agent_stream_rejects_invalid_handshake_types(first, account):
    websocket = _FakeWebSocket(
        json.dumps(first),
        json.dumps(
            {
                "event": "start",
                "start": {
                    "streamSid": "stream",
                    "callSid": "call",
                    "session": "session",
                    "accountSid": account,
                },
            }
        ),
    )
    assert await CloudonixProvider.prepare_agent_stream(websocket, 44, {}) is None
    assert websocket.close.await_args.kwargs["code"] == 4400
