"""A refused request must name the caller and the endpoint, and nothing from the path."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from loguru import logger

from api.services.auth import depends
from api.utils.refused_requests import RefusedRequestLogMiddleware

USER = SimpleNamespace(
    id=3, provider_id="stack-user", selected_organization_id=17, api_key_id=9
)


@pytest.fixture
def events():
    seen = []
    sink = logger.add(lambda m: seen.append(m.record["extra"]), level="INFO")
    yield seen
    logger.remove(sink)


@pytest.fixture
async def client(monkeypatch):
    async def authenticate(key):
        if key != "good":
            raise HTTPException(401)
        return USER

    monkeypatch.setattr(
        depends, "_handle_api_key_auth", AsyncMock(side_effect=authenticate)
    )
    router = APIRouter()

    @router.get("/items/{item_id}")
    async def item(item_id: int, user=Depends(depends.get_user)):
        if item_id != 1:
            raise HTTPException(item_id)
        return {}

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.add_middleware(RefusedRequestLogMiddleware)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


def refused(events):
    return [e for e in events if e.get("security_event") == "request_refused"]


@pytest.mark.parametrize("status", [403, 404])
async def test_names_the_caller_and_the_route(client, events, status):
    r = await client.get(f"/api/v1/items/{status}", headers={"X-API-Key": "good"})
    assert r.status_code == status
    (event,) = refused(events)
    assert {
        "account_id": "stack-user",
        "organization_id": 17,
        "api_key_id": 9,
        "refused_route": "GET /api/v1/items/{item_id}",
        "refused_status": status,
    }.items() <= event.items()


async def test_invalid_input_does_not_leak_the_path(client, events):
    r = await client.get("/api/v1/items/secret", headers={"X-API-Key": "good"})
    assert r.status_code == 422
    assert "secret" not in str(refused(events))


async def test_quiet_for_success_and_for_unknown_callers(client, events):
    assert (
        await client.get("/api/v1/items/1", headers={"X-API-Key": "good"})
    ).status_code == 200
    assert (
        await client.get("/api/v1/items/404", headers={"X-API-Key": "bad"})
    ).status_code == 401
    assert (await client.get("/api/v1/nowhere")).status_code == 404
    assert refused(events) == []
