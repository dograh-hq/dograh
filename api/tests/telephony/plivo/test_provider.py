import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from api.services.telephony.providers import plivo
from api.services.telephony.providers.plivo.provider import PlivoProvider


class _Response:
    status = 201

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def text(self):
        return json.dumps({"request_uuid": "destination-request-uuid"})


class _Session:
    def __init__(self):
        self.post_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def post(self, endpoint, *, json, auth):
        self.post_calls.append((endpoint, json, auth))
        return _Response()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_transfer_call_dials_destination_with_answer_and_hangup_urls(
    managed,
):
    from api.services.telephony.registry import MANAGED_BY

    provider = PlivoProvider(
        {
            "managed_by": MANAGED_BY if managed else None,
            "auth_id": "MA123",
            "auth_token": "secret",
            "from_numbers": ["+15551230001"],
        }
    )
    session = _Session()

    with (
        patch(
            "api.services.telephony.providers.plivo.provider.get_backend_endpoints",
            new=AsyncMock(return_value=("https://backend.test", "wss://backend.test")),
        ),
        patch(
            "api.services.telephony.providers.plivo.provider.aiohttp.ClientSession",
            return_value=session,
        ),
    ):
        result = await provider.transfer_call(
            destination="+15551230002",
            transfer_id="transfer-1",
            conference_name="conference-1",
            timeout=20,
            workflow_run_id=123,
        )

    payload = session.post_calls[0][1]
    assert payload == {
        "to": "+15551230002",
        "from": "15551230001",
        "answer_url": "https://backend.test/api/v1/telephony/plivo/transfer-xml/conference-1/transfer-1",
        "answer_method": "POST",
        "hangup_url": "https://backend.test/api/v1/telephony/plivo/transfer-result/transfer-1"
        + ("?workflow_run_id=123" if managed else ""),
        "hangup_method": "POST",
        "ring_timeout": 20,
    }
    assert result["call_sid"] == "destination-request-uuid"


@pytest.mark.asyncio
async def test_application_rejection_logs_only_redacted_provider_diagnostics(
    monkeypatch,
):
    session = _Session()
    response = _Response()
    response.status = 400
    response.json = AsyncMock(
        return_value={
            "error": "Invalid answer URL for SA-test with private-token Authorization: Bearer other-token",
            "api_id": "request-123",
            "unrelated": "untrusted-body",
        }
    )
    monkeypatch.setattr(session, "post", lambda *args, **kwargs: response)
    monkeypatch.setattr(plivo.aiohttp, "ClientSession", lambda: session)
    monkeypatch.setattr(
        plivo, "get_backend_endpoints", AsyncMock(return_value=("https://test", ""))
    )
    with (
        patch.object(plivo.logger, "error") as log,
        pytest.raises(HTTPException) as exc,
    ):
        await plivo._ensure_application_id(
            {"auth_id": "SA-test", "auth_token": "private-token"}
        )
    assert exc.value.status_code == 400
    assert "Invalid answer URL" not in exc.value.detail
    logged = str(log.call_args)
    assert "Invalid answer URL" in logged and "request-123" in logged
    for secret in ("SA-test", "private-token", "untrusted-body", "other-token"):
        assert secret not in logged


class _JsonResponse:
    def __init__(self, status, payload):
        self.status, self._payload = status, payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self, content_type=None):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _AppSession(_Session):
    def __init__(self, pages):
        super().__init__()
        self.pages = list(pages)
        self.get_calls = []

    def get(self, endpoint, *, params, auth):
        self.get_calls.append(params)
        page = self.pages.pop(0)
        return page if isinstance(page, _JsonResponse) else _JsonResponse(200, page)

    def post(self, endpoint, *, json, auth):
        self.post_calls.append((endpoint, json, auth))
        return _JsonResponse(201, {"app_id": "NEW"})


@pytest.mark.asyncio
async def test_a_managed_retry_reuses_its_application_instead_of_creating_one(
    monkeypatch,
):
    """Managed setup can fail after the Application exists; a retry must not
    pile another one up on the subaccount."""
    session = _AppSession(
        [
            {"meta": {"next": "/2"}, "objects": [{"app_name": "x", "app_id": "1"}]},
            {
                "meta": {"next": None},
                "objects": [{"app_name": "dograh-p1", "app_id": "7"}],
            },
        ]
    )
    monkeypatch.setattr(plivo.aiohttp, "ClientSession", lambda: session)
    monkeypatch.setattr(
        plivo, "get_backend_endpoints", AsyncMock(return_value=("https://test", ""))
    )
    result = await plivo._ensure_application_id(
        {"auth_id": "SA", "auth_token": "t", "provisioning_id": "p1"}
    )
    assert result["application_id"] == "7"
    assert session.post_calls == []
    assert [c["offset"] for c in session.get_calls] == [0, 1]


@pytest.mark.asyncio
async def test_a_managed_setup_creates_its_named_application_once(monkeypatch):
    session = _AppSession([{"meta": {"next": None}, "objects": []}])
    monkeypatch.setattr(plivo.aiohttp, "ClientSession", lambda: session)
    monkeypatch.setattr(
        plivo, "get_backend_endpoints", AsyncMock(return_value=("https://test", ""))
    )
    result = await plivo._ensure_application_id(
        {"auth_id": "SA", "auth_token": "t", "provisioning_id": "p1"}
    )
    assert result["application_id"] == "NEW"
    assert session.post_calls[0][1]["app_name"] == "dograh-p1"


@pytest.mark.parametrize(
    "last_page",
    [
        _JsonResponse(503, {"error": "temporarily unavailable"}),
        _JsonResponse(200, ValueError("invalid JSON")),
        _JsonResponse(200, TimeoutError()),
        {"meta": {"next": None}, "objects": None},
        {"meta": {"next": None}, "objects": [{"app_name": "dograh-p1"}]},
        {"meta": {"next": "/3"}, "objects": []},
        {"objects": []},
    ],
    ids=[
        "http-error",
        "invalid-json",
        "timeout",
        "invalid-list",
        "missing-id",
        "empty-next",
        "missing-meta",
    ],
)
async def test_managed_setup_never_creates_after_an_incomplete_lookup(
    monkeypatch, last_page
):
    session = _AppSession(
        [
            {"meta": {"next": "/2"}, "objects": [{"app_name": "other", "app_id": "1"}]},
            last_page,
        ]
    )
    monkeypatch.setattr(plivo.aiohttp, "ClientSession", lambda: session)
    monkeypatch.setattr(
        plivo, "get_backend_endpoints", AsyncMock(return_value=("https://test", ""))
    )
    with pytest.raises(HTTPException) as error:
        await plivo._ensure_application_id(
            {"auth_id": "SA", "auth_token": "t", "provisioning_id": "p1"}
        )
    assert error.value.status_code == 502
    assert len(session.get_calls) == 2
    assert not session.post_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_inbound_session_settles_without_stop_callback(monkeypatch, disconnect):
    from types import SimpleNamespace
    from uuid import uuid4

    from starlette.websockets import WebSocketDisconnect

    from api.services.telephony.providers.plivo import billing
    from api.services.telephony.registry import MANAGED_BY
    from api.tasks import arq

    provider = PlivoProvider({"managed_by": MANAGED_BY})
    call_id = str(uuid4())
    run = SimpleNamespace(
        initial_context={"direction": "inbound"},
        gathered_context={"call_id": call_id},
    )
    socket = AsyncMock()
    socket.receive_text.return_value = json.dumps(
        {"event": "start", "start": {"streamId": "s", "callId": str(uuid4())}}
    )
    monkeypatch.setattr(billing, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(arq, "enqueue_job", AsyncMock())
    with (
        patch(
            "api.services.telephony.providers.plivo.provider.db_client.get_workflow_run",
            new=AsyncMock(return_value=run),
        ),
        patch(
            "api.services.pipecat.run_pipeline.run_pipeline_telephony",
            new_callable=AsyncMock,
        ) as pipeline,
    ):
        if disconnect:
            pipeline.side_effect = WebSocketDisconnect()
            with pytest.raises(WebSocketDisconnect):
                await provider.handle_websocket(socket, 7, 11, 123)
        else:
            await provider.handle_websocket(socket, 7, 11, 123)
    arq.enqueue_job.assert_awaited_once_with(
        "settle_managed_call",
        "plivo",
        11,
        call_id,
        123,
        _job_id=f"managed-call:plivo:11:{call_id}",
    )


@pytest.mark.parametrize(
    "data, status",
    [
        ({"Event": "StopStream"}, "in-progress"),
        ({"Event": "Stopped"}, "in-progress"),
        ({"Event": "Hangup"}, "completed"),
        ({"Event": "StopStream", "CallStatus": "completed"}, "completed"),
    ],
)
def test_only_phone_leg_termination_is_terminal(data, status):
    assert PlivoProvider({}).parse_status_callback(data)["status"] == status
