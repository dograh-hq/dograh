"""Status callback route tests for Exotel."""

import json
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from api.services.telephony.providers.exotel.provider import ExotelProvider
from api.services.telephony.providers.exotel.routes import handle_exotel_status_callback
from api.tests.telephony.webhook_helpers import mock_webhook_run


def _provider() -> ExotelProvider:
    return ExotelProvider(
        {
            "account_sid": "exotelaccount",
            "api_key": "key123",
            "api_token": "token456",
            "from_numbers": ["+9180XXXXXXX1"],
        }
    )


def _form_request(
    path: str,
    form_data: dict[str, str],
    *,
    query_string: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    body = urlencode(form_data).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    default_headers = [(b"content-type", b"application/x-www-form-urlencoded")]
    if headers:
        default_headers.extend(headers)

    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "server": ("example.test", 443),
            "path": path,
            "query_string": query_string,
            "headers": default_headers,
        },
        receive,
    )


def _json_request(path: str, payload) -> Request:
    body = (
        payload
        if isinstance(payload, (bytes, bytearray))
        else json.dumps(payload).encode("utf-8")
    )

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "server": ("example.test", 443),
            "path": path,
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        },
        receive,
    )


def _authed_form_request(
    provider: ExotelProvider, form_data: dict[str, str]
) -> Request:
    token = provider._status_callback_token(42)
    return _form_request(
        "/api/v1/telephony/exotel/status-callback/42",
        form_data,
        query_string=f"exotel_auth={token}".encode(),
    )


@pytest.mark.asyncio
async def test_status_callback_happy_path():
    provider = _provider()
    gathered_context = {"call_id": "call-1"}
    request = _authed_form_request(
        provider,
        {
            "CallSid": "call-1",
            "Status": "completed",
            "From": "+919999999999",
            "To": "+9180XXXXXXX1",
            "Duration": "15",
            "Direction": "outbound-api",
        },
    )

    with (
        mock_webhook_run(
            provider, run_id=42, organization_id=9, gathered_context=gathered_context
        ),
        patch(
            "api.services.telephony.providers.exotel.routes._process_status_update",
            new_callable=AsyncMock,
        ) as process_status,
    ):
        result = await handle_exotel_status_callback(42, request)

    assert result == {"status": "success"}
    process_status.assert_awaited_once()
    args = process_status.await_args.args
    assert args[0] == 42
    assert args[1].call_id == "call-1"
    assert args[1].status == "completed"
    assert args[1].from_number == "+919999999999"
    assert args[1].to_number == "+9180XXXXXXX1"
    assert args[1].duration == "15"
    assert args[1].direction == "outbound-api"


@pytest.mark.asyncio
async def test_status_callback_rejects_missing_auth():
    provider = _provider()
    gathered_context = {"call_id": "call-1"}
    request = _form_request(
        "/api/v1/telephony/exotel/status-callback/42",
        {"CallSid": "call-1", "Status": "completed"},
    )

    with (
        mock_webhook_run(
            provider, run_id=42, organization_id=9, gathered_context=gathered_context
        ),
        patch(
            "api.services.telephony.providers.exotel.routes._process_status_update",
            new_callable=AsyncMock,
        ) as process_status,
        pytest.raises(HTTPException) as exc,
    ):
        await handle_exotel_status_callback(42, request)

    assert exc.value.status_code == 401
    process_status.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("call_sid", ["attacker-call-id", "\ud800"])
async def test_status_callback_rejects_call_sid_mismatch(call_sid):
    provider = _provider()
    gathered_context = {"call_id": "expected-exotel-call"}
    request = _json_request(
        "/api/v1/telephony/exotel/status-callback/42",
        {"CallSid": call_sid, "Status": "completed"},
    )
    request.scope["query_string"] = (
        f"exotel_auth={provider._status_callback_token(42)}".encode()
    )

    with (
        mock_webhook_run(
            provider, run_id=42, organization_id=9, gathered_context=gathered_context
        ),
        patch(
            "api.services.telephony.providers.exotel.routes._process_status_update",
            new_callable=AsyncMock,
        ) as process_status,
        pytest.raises(HTTPException) as exc,
    ):
        await handle_exotel_status_callback(42, request)

    assert exc.value.status_code == 403
    process_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_callback_rejects_missing_bound_call_id():
    provider = _provider()
    gathered_context = {}
    request = _authed_form_request(
        provider,
        {"CallSid": "call-1", "Status": "completed"},
    )

    with (
        patch("api.services.telephony.webhooks.asyncio.sleep", AsyncMock()),
        mock_webhook_run(
            provider,
            run_id=42,
            organization_id=9,
            call_id="call-1",
            gathered_context=gathered_context,
        ),
        patch(
            "api.services.telephony.providers.exotel.routes._process_status_update",
            new_callable=AsyncMock,
        ) as process_status,
        pytest.raises(HTTPException) as exc,
    ):
        await handle_exotel_status_callback(42, request)

    assert exc.value.status_code == 503
    process_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_callback_malformed_json_does_not_500():
    request = _json_request(
        "/api/v1/telephony/exotel/status-callback/42",
        b"{not-json",
    )

    result = await handle_exotel_status_callback(42, request)
    assert result["status"] == "ignored"
    assert result["reason"] == "malformed_body"


@pytest.mark.asyncio
async def test_status_callback_missing_run_ignored():
    request = _form_request(
        "/api/v1/telephony/exotel/status-callback/99",
        {"CallSid": "call-1", "Status": "completed"},
    )

    with patch(
        "api.services.telephony.webhooks.db_client.get_telephony_webhook_run",
        return_value=None,
    ):
        result = await handle_exotel_status_callback(99, request)

    assert result == {"status": "ignored", "reason": "workflow_run_not_found"}


async def test_authenticated_terminal_callback_recovers_uncertain_placement():
    from api.services.telephony import webhooks
    from api.services.telephony.outbound_call import OutboundAttempt

    provider = _provider()
    attempt = OutboundAttempt()
    token = provider._status_callback_token(42)
    request = _form_request(
        "/api/v1/telephony/exotel/status-callback/42",
        {"CallSid": "call-1", "Status": "completed"},
        query_string=f"exotel_auth={token}&attempt_token={attempt.token}".encode(),
    )
    carrier_record = {
        "Call": {"Sid": "call-1", "Status": "completed", "From": "+919999999999"}
    }
    with (
        mock_webhook_run(
            provider,
            run_id=42,
            attempt=attempt,
            config_id=55,
            gathered_context={"call_initiation_uncertain": True},
        ),
        patch.object(
            provider, "get_call_status", AsyncMock(return_value=carrier_record)
        ) as lookup,
        patch.object(
            webhooks.db_client,
            "bind_verified_outbound_call",
            AsyncMock(return_value=True),
        ) as bind,
        patch(
            "api.services.telephony.providers.exotel.routes._process_status_update",
            new_callable=AsyncMock,
        ) as process,
    ):
        await handle_exotel_status_callback(42, request)
    lookup.assert_awaited_once_with("call-1")
    bind.assert_awaited_once_with(
        42,
        organization_id=11,
        provider="exotel",
        config_id=55,
        attempt_id=attempt.token,
        call_id="call-1",
        expected_destination="+919999999999",
    )
    process.assert_awaited_once()
