"""Refusals must name the caller, or repeated probing cannot be tied to an account."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from loguru import logger

from api.routes.knowledge_base import process_document
from api.schemas.knowledge_base import ProcessDocumentRequestSchema
from api.services.auth import depends
from api.utils import url_security
from api.utils.request_actor import actor_fields, clear_actor, set_actor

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
        url_security._public_addresses(["10.0.0.1"], "URL")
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
    assert ACTOR.items() <= events[-1].items()
