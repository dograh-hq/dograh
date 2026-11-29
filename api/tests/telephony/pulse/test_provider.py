"""Unit tests for the Pulse (ConnectHub) telephony provider."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from api.db import db_client
from api.enums import TelephonyCallStatus, WorkflowRunState
from api.services.telephony.providers import pulse as pulse_pkg
from api.services.telephony.providers.pulse import client as client_mod
from api.services.telephony.providers.pulse import provider as provider_mod
from api.services.telephony.providers.pulse.client import (
    PulseAPIError,
    PulseClient,
    disposition_to_status,
    to_pulse_number,
)
from api.services.telephony.providers.pulse.config import PulseConfigurationRequest
from api.services.telephony.providers.pulse.provider import (
    PulseHandshakeError,
    PulseProvider,
    read_pulse_handshake,
    stream_ids,
)

# Captured from a live Pulse click-to-call (2026-11-29).
START_MSG = {
    "event": "start",
    "sequence_number": 1,
    "call_direction": "Outbound",
    "stream_sid": "cb79d4a0-3fdc-4fd1-9b92-941c2174ad91",
    "start": {
        "stream_sid": "cb79d4a0-3fdc-4fd1-9b92-941c2174ad91",
        "call_sid": "dograh-wsprobe-005",
        "account_sid": "",
        "from": "1600118016",
        "to": "9042155607",
        "custom_parameters": {"data1": "dograh_probe", "data2": "run_0"},
        "media_format": {
            "encoding": "audio/x-l16",
            "sample_rate": 8000,
            "bit_rate": 16,
        },
    },
}

# From the ConnectHub call log API documentation.
CALL_LOG_RECORD = {
    "callId": "ec02503c-2dc3-4fcc-a8aa-260f2294e756",
    "direction": "Inbound",
    "cliName": "914445847488",
    "customerPhone": "+918668124849",
    "duration": 3,
    "callDateTime": "2026-06-10 15:18:05",
    "disposition": "ANSWERED",
    "recordingUrl": "https://example.invalid/rec.mp3",
    "wssUrl": "wss://echo.websocket.org",
}


def _provider(**overrides) -> PulseProvider:
    config = {
        "accountcode": "ACME",
        "membername": "ADMIN_ACME",
        "memberpassword": "secret",
        "inbound_ws_token": "tok123",
        "from_numbers": ["+911600118016"],
    }
    config.update(overrides)
    return PulseProvider(config)


class FakeWebSocket:
    def __init__(self, messages):
        self._messages = [json.dumps(m) if isinstance(m, dict) else m for m in messages]
        self.closed = None

    async def receive_text(self):
        if not self._messages:
            raise AssertionError("no more messages")
        return self._messages.pop(0)

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)


@pytest.fixture(autouse=True)
def _clear_token_cache():
    client_mod._TOKEN_CACHE.clear()
    yield
    client_mod._TOKEN_CACHE.clear()


# --------------------------------------------------------------- helpers


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("+919042155607", "9042155607"),
        ("919042155607", "9042155607"),
        ("09042155607", "9042155607"),
        ("9042155607", "9042155607"),
        ("+911600118016", "1600118016"),
    ],
)
def test_to_pulse_number(raw, expected):
    assert to_pulse_number(raw) == expected


def test_disposition_to_status():
    assert disposition_to_status("ANSWERED") == TelephonyCallStatus.COMPLETED
    assert disposition_to_status("no answer") == TelephonyCallStatus.NO_ANSWER
    assert disposition_to_status("BUSY") == TelephonyCallStatus.BUSY
    assert disposition_to_status("weird") is None
    assert disposition_to_status(None) is None


def test_validate_config_requires_credentials():
    assert _provider().validate_config() is True
    assert _provider(memberpassword=None).validate_config() is False


def test_config_rejects_non_https_url():
    with pytest.raises(ValidationError):
        PulseConfigurationRequest(
            accountcode="a", membername="b", memberpassword="c", api_base_url="http://x"
        )
    ok = PulseConfigurationRequest(accountcode="a", membername="b", memberpassword="c")
    assert ok.provider == "pulse"


# ---------------------------------------------------------------- client


async def test_client_refreshes_token_on_401():
    client = PulseClient(accountcode="A", membername="B", memberpassword="C")
    calls = []

    async def fake_post(url, body, token=None):
        calls.append((url, token))
        if url.endswith("/auth/token"):
            return 200, {
                "token": f"t{len([c for c in calls if c[0].endswith('/auth/token')])}"
            }
        if token == "t1":
            return 401, {"error": "Unauthorized"}
        return 200, {"status": "SUCCESS", "code": "200", "unique_call_identifier": "u"}

    with patch.object(client, "_post_json", side_effect=fake_post):
        result = await client.click_to_call(
            ws_url="wss://x",
            agent_phone_number="+911600118016",
            user_phone_number="+919042155607",
            unique_call_identifier="u",
            custom_parameters={},
        )

    assert result["status"] == "SUCCESS"
    tokens_used = [t for url, t in calls if not url.endswith("/auth/token")]
    assert tokens_used == ["t1", "t2"]


async def test_click_to_call_failure_raises_with_message():
    client = PulseClient(accountcode="A", membername="B", memberpassword="C")
    client_mod._TOKEN_CACHE[client._cache_key] = "tok"
    with patch.object(
        client,
        "_post_json",
        AsyncMock(
            return_value=(
                400,
                {
                    "status": "FAILED",
                    "message": "Phone number 1 does not exist for this account",
                },
            )
        ),
    ):
        with pytest.raises(PulseAPIError, match="does not exist") as exc:
            await client.click_to_call(
                ws_url="wss://x",
                agent_phone_number="1",
                user_phone_number="2",
                unique_call_identifier="u",
                custom_parameters={},
            )
    assert exc.value.status_code == 400


async def test_click_to_call_sends_10_digit_numbers():
    client = PulseClient(accountcode="A", membername="B", memberpassword="C")
    client_mod._TOKEN_CACHE[client._cache_key] = "tok"
    post = AsyncMock(return_value=(200, {"status": "SUCCESS"}))
    with patch.object(client, "_post_json", post):
        await client.click_to_call(
            ws_url="wss://x",
            agent_phone_number="+911600118016",
            user_phone_number="+919042155607",
            unique_call_identifier="u",
            custom_parameters={"k": "v"},
        )
    url, body, token = post.call_args.args
    assert body["agent_phone_number"] == "1600118016"
    assert body["user_phone_number"] == "9042155607"
    assert token == "tok"


async def test_fetch_call_log_not_found_returns_none():
    client = PulseClient(accountcode="A", membername="B", memberpassword="C")
    client_mod._TOKEN_CACHE[client._cache_key] = "tok"
    with patch.object(
        client, "_post_json", AsyncMock(return_value=(200, {"status": "NOT_FOUND"}))
    ):
        assert await client.fetch_call_log("x") is None
    with patch.object(
        client,
        "_post_json",
        AsyncMock(
            return_value=(
                200,
                {"status": "SUCCESS", "count": 1, "data": [CALL_LOG_RECORD]},
            )
        ),
    ):
        assert (await client.fetch_call_log("x"))["callId"] == CALL_LOG_RECORD["callId"]


# -------------------------------------------------------------- outbound


async def test_initiate_call_builds_request_and_starts_watchdog():
    provider = _provider()
    click = AsyncMock(return_value={"status": "SUCCESS"})
    with (
        patch.object(PulseClient, "click_to_call", click),
        patch.object(
            provider_mod,
            "get_backend_endpoints",
            AsyncMock(return_value=("https://api.example", "wss://api.example")),
        ),
        patch.object(provider_mod, "_spawn") as spawn,
    ):
        result = await provider.initiate_call(
            to_number="+919042155607",
            webhook_url="ignored",
            workflow_run_id=42,
            workflow_id=7,
            organization_id=3,
        )

    kwargs = click.call_args.kwargs
    assert kwargs["ws_url"].startswith("wss://api.example/api/v1/telephony/ws/7/3/42")
    assert kwargs["agent_phone_number"] == "+911600118016"
    assert kwargs["user_phone_number"] == "+919042155607"
    assert kwargs["unique_call_identifier"] == result.call_id
    assert result.call_id.startswith("dograh-42-")
    assert result.provider_metadata == {"call_id": result.call_id}
    assert result.caller_number == "+911600118016"
    spawn.assert_called_once()
    spawn.call_args.args[0].close()  # silence "never awaited"


async def test_initiate_call_requires_caller_id():
    provider = _provider(from_numbers=[])
    with pytest.raises(ValueError, match="No phone numbers"):
        await provider.initiate_call(
            to_number="+919042155607",
            webhook_url="",
            workflow_run_id=1,
            workflow_id=1,
            organization_id=1,
        )


async def test_watchdog_marks_unconnected_run_no_answer():
    provider = _provider()
    run = SimpleNamespace(is_completed=False, state=WorkflowRunState.INITIALIZED.value)
    with (
        patch.object(provider_mod, "UNANSWERED_TIMEOUT_S", 0),
        patch.object(db_client, "get_workflow_run_by_id", AsyncMock(return_value=run)),
        patch.object(provider, "_safe_fetch_call_log", AsyncMock(return_value=None)),
        patch.object(PulseProvider, "_apply_status", AsyncMock()) as apply,
    ):
        await provider._watch_unanswered(42, "dograh-42-abc")

    run_id, parsed = apply.call_args.args
    assert run_id == 42
    assert parsed["status"] == TelephonyCallStatus.NO_ANSWER.value
    assert parsed["call_id"] == "dograh-42-abc"


async def test_watchdog_uses_pulse_disposition_when_available():
    provider = _provider()
    run = SimpleNamespace(is_completed=False, state=WorkflowRunState.INITIALIZED.value)
    record = {**CALL_LOG_RECORD, "disposition": "BUSY", "direction": "Outbound"}
    with (
        patch.object(provider_mod, "UNANSWERED_TIMEOUT_S", 0),
        patch.object(db_client, "get_workflow_run_by_id", AsyncMock(return_value=run)),
        patch.object(provider, "_safe_fetch_call_log", AsyncMock(return_value=record)),
        patch.object(PulseProvider, "_apply_status", AsyncMock()) as apply,
    ):
        await provider._watch_unanswered(42, "dograh-42-abc")
    assert apply.call_args.args[1]["status"] == TelephonyCallStatus.BUSY.value


async def test_watchdog_ignores_connected_run():
    provider = _provider()
    run = SimpleNamespace(is_completed=False, state=WorkflowRunState.RUNNING.value)
    with (
        patch.object(provider_mod, "UNANSWERED_TIMEOUT_S", 0),
        patch.object(db_client, "get_workflow_run_by_id", AsyncMock(return_value=run)),
        patch.object(PulseProvider, "_apply_status", AsyncMock()) as apply,
    ):
        await provider._watch_unanswered(42, "dograh-42-abc")
    apply.assert_not_called()


def test_parse_status_callback_from_call_log():
    parsed = _provider().parse_status_callback(CALL_LOG_RECORD)
    assert parsed["status"] == TelephonyCallStatus.COMPLETED.value
    assert parsed["duration"] == 3
    assert parsed["direction"] == "inbound"
    assert parsed["from_number"] == "+918668124849"
    assert parsed["to_number"] == "914445847488"


# --------------------------------------------------------------- websocket


async def test_read_handshake_returns_start():
    ws = FakeWebSocket([{"event": "connected"}, START_MSG])
    start = await read_pulse_handshake(ws)
    assert stream_ids(start) == (
        "cb79d4a0-3fdc-4fd1-9b92-941c2174ad91",
        "dograh-wsprobe-005",
    )


async def test_read_handshake_rejects_missing_ids():
    bad = {"event": "start", "start": {"stream_sid": "s"}}
    with pytest.raises(PulseHandshakeError, match="Missing stream identifiers"):
        await read_pulse_handshake(FakeWebSocket([{"event": "connected"}, bad]))


async def test_handle_websocket_runs_pipeline_with_stream_ids():
    provider = _provider()
    ws = FakeWebSocket([{"event": "connected"}, START_MSG])
    with patch.object(PulseProvider, "run_stream", AsyncMock()) as run_stream:
        await provider.handle_websocket(ws, 7, 3, 42)
    kwargs = run_stream.call_args.kwargs
    assert kwargs["stream_sid"] == "cb79d4a0-3fdc-4fd1-9b92-941c2174ad91"
    assert kwargs["call_sid"] == "dograh-wsprobe-005"
    assert kwargs["workflow_run_id"] == 42


async def test_handle_websocket_closes_on_bad_handshake():
    ws = FakeWebSocket([{"event": "media"}])
    await _provider().handle_websocket(ws, 7, 3, 42)
    assert ws.closed[0] == 4400


# ----------------------------------------------------------------- inbound


def test_parse_inbound_start_message():
    data = PulseProvider.parse_inbound_webhook(
        {**START_MSG, "call_direction": "Inbound"}
    )
    assert data.provider == "pulse"
    assert data.call_id == "dograh-wsprobe-005"
    assert data.direction == "inbound"
    assert data.from_number == "1600118016"
    assert data.to_number == "9042155607"
    assert data.account_id is None
    assert data.to_country == "IN"


def test_never_claims_http_webhooks():
    assert PulseProvider.can_handle_webhook({"CallSid": "x"}, {}) is False


async def test_inbound_signature_fails_closed():
    assert await _provider().verify_inbound_signature("u", {}, {}) is False


async def test_configure_inbound_maps_number_to_token_url():
    provider = _provider()
    mapper = AsyncMock(return_value={"message": "CallFlow Mapped Successfully"})
    with (
        patch.object(PulseClient, "map_inbound_number", mapper),
        patch.object(
            provider_mod,
            "get_backend_endpoints",
            AsyncMock(return_value=("https://api.example", "wss://api.example")),
        ),
    ):
        result = await provider.configure_inbound("+911600118016", "https://ignored")
    assert result.ok is True
    assert mapper.call_args.kwargs == {
        "cli_number": "+911600118016",
        "wss_url": "wss://api.example/api/v1/telephony/pulse/inbound/tok123",
        "frequency": 8000,
    }


async def test_configure_inbound_detach_is_noop():
    with patch.object(PulseClient, "map_inbound_number", AsyncMock()) as mapper:
        result = await _provider().configure_inbound("+911600118016", None)
    assert result.ok is True
    mapper.assert_not_called()


async def test_configure_inbound_surfaces_pulse_error():
    with (
        patch.object(
            PulseClient,
            "map_inbound_number",
            AsyncMock(
                side_effect=PulseAPIError(
                    "Pulse inbound mapping failed (HTTP 400): nope"
                )
            ),
        ),
        patch.object(
            provider_mod,
            "get_backend_endpoints",
            AsyncMock(return_value=("https://api.example", "wss://api.example")),
        ),
    ):
        result = await _provider().configure_inbound("+911600118016", "https://x")
    assert result.ok is False
    assert "nope" in result.message


# ------------------------------------------------------- credentials on save


async def test_preprocess_mints_inbound_token_and_validates_login():
    with patch.object(PulseClient, "get_token", AsyncMock(return_value="t")):
        creds = await pulse_pkg._preprocess_credentials_on_save(
            {"accountcode": "A", "membername": "B", "memberpassword": "C"}
        )
    assert len(creds["inbound_ws_token"]) >= 32


async def test_preprocess_keeps_existing_token():
    with patch.object(PulseClient, "get_token", AsyncMock(return_value="t")):
        creds = await pulse_pkg._preprocess_credentials_on_save(
            {
                "accountcode": "A",
                "membername": "B",
                "memberpassword": "C",
                "inbound_ws_token": "keep",
            },
            {"inbound_ws_token": "keep"},
        )
    assert creds["inbound_ws_token"] == "keep"


async def test_preprocess_rejects_bad_login():
    with patch.object(
        PulseClient,
        "get_token",
        AsyncMock(
            side_effect=PulseAPIError("Pulse authentication failed", status_code=401)
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await pulse_pkg._preprocess_credentials_on_save(
                {"accountcode": "A", "membername": "B", "memberpassword": "bad"}
            )
    assert exc.value.status_code == 400


def test_spec_registration():
    spec = pulse_pkg.SPEC
    assert spec.name == "pulse"
    assert spec.transport_sample_rate == 8000
    assert spec.account_id_credential_field == "accountcode"
    assert "inbound_ws_token" in spec.server_managed_credential_fields
    sensitive = {f.name for f in spec.ui_metadata.fields if f.sensitive}
    assert {"accountcode", "membername", "memberpassword"} <= sensitive
