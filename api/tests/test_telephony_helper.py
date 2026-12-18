"""Tests for shared telephony webhook request parsing."""

from urllib.parse import urlencode
import base64
import hashlib
import json
import time
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from api.utils.telephony_helper import parse_webhook_request
from api.utils import webhook_capture


def _request(
    *,
    method: str = "GET",
    query_string: bytes = b"",
    body: bytes = b"",
    content_type: bytes | None = None,
) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if content_type is not None:
        headers.append((b"content-type", content_type))

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": method,
            "scheme": "https",
            "server": ("example.test", 443),
            "path": "/api/v1/telephony/inbound/run",
            "query_string": query_string,
            "headers": headers,
        },
        receive,
    )


@pytest.mark.asyncio
async def test_parse_webhook_request_reads_get_query_params():
    """Exotel Voicebot GET has no form Content-Type; Starlette form() is empty."""
    request = _request(
        method="GET",
        query_string=(
            b"CallSid=call-inbound-1&AccountSid=exotelaccount"
            b"&From=%2B919876543210&To=%2B9180XXXXXXX1&Direction=incoming"
        ),
    )

    webhook_data, raw_body = await parse_webhook_request(request)

    assert webhook_data["CallSid"] == "call-inbound-1"
    assert webhook_data["AccountSid"] == "exotelaccount"
    assert webhook_data["From"] == "+919876543210"
    assert webhook_data["To"] == "+9180XXXXXXX1"
    assert raw_body == ""


@pytest.mark.asyncio
async def test_parse_webhook_request_prefers_json_body():
    request = _request(
        method="POST",
        body=b'{"CallSid":"from-json","AccountSid":"acct"}',
        content_type=b"application/json",
    )

    webhook_data, _ = await parse_webhook_request(request)

    assert webhook_data == {"CallSid": "from-json", "AccountSid": "acct"}


@pytest.mark.asyncio
async def test_parse_webhook_request_reads_form_body():
    form = urlencode({"CallSid": "from-form", "AccountSid": "acct"}).encode()
    request = _request(
        method="POST",
        body=form,
        content_type=b"application/x-www-form-urlencoded",
    )

    webhook_data, _ = await parse_webhook_request(request)

    assert webhook_data["CallSid"] == "from-form"
    assert webhook_data["AccountSid"] == "acct"


@pytest.mark.asyncio
async def test_parse_webhook_request_empty_get_raises():
    request = _request(method="GET")

    with pytest.raises(ValueError, match="Unable to parse webhook data"):
        await parse_webhook_request(request)


@pytest.mark.asyncio
async def test_capture_preserves_wire_body_query_and_duplicate_fields(monkeypatch):
    records = []
    monkeypatch.setattr(
        webhook_capture,
        "logger",
        SimpleNamespace(
            info=lambda template, record: records.append(json.loads(record))
        ),
    )
    monkeypatch.setenv("TELEPHONY_WEBHOOK_CAPTURE_UNTIL", str(time.time() + 60))
    body = b"CallUUID=capture-test&AuthID=SA_FIRST&AuthID=SA_SECOND&CallerName=%2B123"
    query = b"AuthID=SA_QUERY&ServerPort=5060"
    request = _request(
        method="POST",
        body=body,
        query_string=query,
        content_type=b"application/x-www-form-urlencoded",
    )
    request.scope["headers"].extend(
        [
            (b"authid", b"SA_HEADER"),
            (b"authorization", b"Bearer test-secret"),
            (b"cookie", b"session=test-session"),
        ]
    )
    parsed, raw = await parse_webhook_request(request)
    received, result = records
    assert base64.b64decode(received["body_base64"]) == body
    assert received["body_sha256"] == hashlib.sha256(body).hexdigest()
    assert received["body_length"] == len(body)
    assert received["body_truncated"] is False
    assert base64.b64decode(received["query_base64"]) == query
    assert ["authid", "SA_HEADER"] in received["headers"]
    assert "test-secret" not in json.dumps(records)
    assert "test-session" not in json.dumps(records)
    assert received["capture_id"] == result["capture_id"]
    assert result["payload"] == parsed
    assert parsed["AuthID"] == "SA_SECOND"
    assert "ServerPort" not in parsed  # Existing body-first parsing is unchanged.
    assert raw.encode() == body
    assert await request.body() == body


@pytest.mark.asyncio
@pytest.mark.parametrize("until", [None, "0", "invalid"])
async def test_capture_disabled_or_expired_does_not_log(monkeypatch, until):
    records = []
    monkeypatch.setattr(
        webhook_capture,
        "logger",
        SimpleNamespace(info=lambda *args: records.append(args)),
    )
    if until is None:
        monkeypatch.delenv("TELEPHONY_WEBHOOK_CAPTURE_UNTIL", raising=False)
    else:
        monkeypatch.setenv("TELEPHONY_WEBHOOK_CAPTURE_UNTIL", until)
    parsed, _ = await parse_webhook_request(_request(query_string=b"AuthID=SA_TEST"))
    assert parsed == {"AuthID": "SA_TEST"}
    assert records == []


@pytest.mark.asyncio
async def test_capture_excludes_other_routes(monkeypatch):
    records = []
    monkeypatch.setattr(
        webhook_capture,
        "logger",
        SimpleNamespace(info=lambda *args: records.append(args)),
    )
    monkeypatch.setenv("TELEPHONY_WEBHOOK_CAPTURE_UNTIL", str(time.time() + 60))
    request = _request(query_string=b"AuthID=SA_TEST")
    request.scope["path"] = "/api/v1/other"
    await parse_webhook_request(request)
    assert records == []
