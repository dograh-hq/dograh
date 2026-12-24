"""Refusals must name the caller, or repeated probing cannot be tied to an account."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from loguru import logger

from api.routes.knowledge_base import process_document
from api.routes.workflow_recording import create_recordings
from api.schemas.knowledge_base import ProcessDocumentRequestSchema
from api.services import tool_management
from api.services.auth import depends
from api.utils import url_security
from api.utils.request_actor import actor_fields, clear_actor, set_actor
from api.utils.upload_refusals import upload_refusal_reason

USER = SimpleNamespace(id=3, provider_id="stack-user", selected_organization_id=17)
ACTOR = {"account_id": "stack-user", "organization_id": 17}


@pytest.fixture(autouse=True)
def no_caller():
    clear_actor()
    yield
    clear_actor()


@pytest.fixture
def events():
    seen = []
    sink = logger.add(lambda m: seen.append(m.record["extra"]), level="WARNING")
    yield seen
    logger.remove(sink)


async def test_blocked_destination_names_the_signed_in_caller(monkeypatch, events):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(depends, "_handle_api_key_auth", AsyncMock(return_value=USER))
    app = FastAPI()

    @app.get("/")
    async def route(user=Depends(depends.get_user)):
        with pytest.raises(ValueError):
            await url_security.public_addresses("169.254.169.254")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/", headers={"X-API-Key": "k"})).status_code == 200
    blocked = [
        e for e in events if e.get("security_event") == "blocked_outbound_destination"
    ]
    assert len(blocked) == 1
    assert ACTOR.items() <= blocked[0].items()


async def test_blocked_destination_without_a_caller(events):
    with pytest.raises(ValueError):
        url_security._public_addresses(["10.0.0.1"], "URL", "10.0.0.1")
    assert events[-1]["security_event"] == "blocked_outbound_destination"
    assert "account_id" not in events[-1]


def test_incomplete_user_does_not_fail_the_request():
    set_actor(SimpleNamespace(id=3))
    assert actor_fields() == {"account_id": None, "organization_id": None}


async def test_failed_authentication_clears_the_previous_caller(monkeypatch):
    set_actor(USER)
    monkeypatch.setattr(
        depends, "_handle_api_key_auth", AsyncMock(side_effect=HTTPException(401))
    )
    with pytest.raises(HTTPException):
        await depends.get_user(x_api_key="bad")
    assert actor_fields() == {}


async def test_foreign_document_key_names_the_caller(events):
    set_actor(USER)
    request = ProcessDocumentRequestSchema(
        document_uuid="0b8f6b0e-6f0e-4c39-9d5c-0d8f8d3f1a11",
        s3_key="transcripts/123.txt",
    )
    with pytest.raises(HTTPException):
        await process_document(request, user=USER)
    assert events[-1]["security_event"] == "foreign_upload_key"
    assert events[-1]["refused_reason"] == "call_artifact"
    assert ACTOR.items() <= events[-1].items()


@pytest.mark.parametrize(
    "url, host",
    [
        ("http://localhost/admin?token=secret", "localhost:80"),
        ("https://127.0.0.1:8443/admin?token=secret", "127.0.0.1:8443"),
    ],
)
async def test_refused_url_is_told_apart_without_its_path(
    monkeypatch, events, url, host
):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    set_actor(USER)
    purpose = url_security.Destination.HTTP
    for attempt in (url, url.replace("secret", "x"), url.replace("admin", "other")):
        with pytest.raises(ValueError):
            await url_security.resolve_destination(attempt, purpose)
    with pytest.raises(ValueError):
        url_security.resolve_destination_sync(url, purpose)
    targets = [e["refused_target"] for e in events]
    assert len(targets) == 4
    assert targets[0] == targets[1] == targets[3] != targets[2]
    assert all(t.startswith(f"{host}#") for t in targets)
    assert not any(word in str(events) for word in ("admin", "other", "secret"))
    assert all(ACTOR.items() <= e.items() for e in events)


@pytest.mark.parametrize(
    "key, reason",
    [
        ("knowledge_base/17/other-upload/a.pdf", "document_mismatch"),
        ("knowledge_base/18/upload/a.pdf", "other_workspace"),
        ("recordings/18/abc/a.wav", "other_workspace"),
        ("transcripts/123.txt", "call_artifact"),
        ("recordings/123.wav", "call_artifact"),
        ("recordings/42/user.wav", "call_artifact"),
        ("recordings/17/user.wav", "call_artifact"),
        ("workflow-runs/18/42/mixed.wav", "other_workspace"),
        ("workflow-runs/17/42/mixed.wav", "document_mismatch"),
        ("a.pdf", "malformed"),
        ("", "malformed"),
        (None, "malformed"),
    ],
)
def test_upload_refusal_reason(key, reason):
    assert upload_refusal_reason(17, key) == reason


async def test_recording_batch_logs_its_most_serious_reason(events):
    set_actor(USER)
    keys = ["a.wav", "recordings/18/abc/a.wav", "recordings/17/other/a.wav"]
    request = SimpleNamespace(
        recordings=[SimpleNamespace(storage_key=k, recording_id="abc") for k in keys]
    )
    with pytest.raises(HTTPException):
        await create_recordings(request, user=USER)
    assert [e["refused_reason"] for e in events] == ["other_workspace"]
    assert ACTOR.items() <= events[0].items()


async def test_tool_limit_names_the_caller(monkeypatch, events):
    org = SimpleNamespace(created_at=None)
    monkeypatch.setattr(tool_management, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        tool_management.db_client,
        "get_organization_by_id",
        AsyncMock(return_value=org),
    )
    monkeypatch.setattr(
        tool_management.rate_limiter, "acquire_token", AsyncMock(return_value=False)
    )
    set_actor(USER)
    with pytest.raises(tool_management.ToolManagementError):
        await tool_management.enforce_tool_authoring_limit(42)
    assert events[-1]["account_id"] == "stack-user"
    assert events[-1]["organization_id"] == 42
