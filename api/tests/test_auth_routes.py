from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

import api.routes.auth as auth_routes
from api.routes.auth import router
from api.services.auth import depends as auth_depends
from api.services.auth.depends import get_user
from api.utils.auth import create_jwt_token, hash_password, verify_password

PASSWORDS = {"current_password": "old password", "new_password": "new password"}


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


def test_stack_mode_hides_email_password_auth_routes(monkeypatch):
    monkeypatch.setattr(auth_depends, "AUTH_PROVIDER", "stack")
    client = TestClient(_make_test_app())

    signup_response = client.post(
        "/auth/signup",
        json={
            "email": "user@example.com",
            "password": "password123",
            "name": "User",
        },
    )
    login_response = client.post(
        "/auth/login",
        json={
            "email": "user@example.com",
            "password": "password123",
        },
    )

    assert signup_response.status_code == 404
    assert signup_response.json() == {"detail": "Not found"}
    assert login_response.status_code == 404
    assert login_response.json() == {"detail": "Not found"}
    assert client.post("/auth/change-password", json=PASSWORDS).status_code == 404


def test_change_password_requires_local_session(monkeypatch):
    monkeypatch.setattr(auth_depends, "AUTH_PROVIDER", "local")
    client = TestClient(_make_test_app())
    for headers in ({}, {"X-API-Key": "api-key"}, {"Authorization": "Bearer invalid"}):
        response = client.post("/auth/change-password", json=PASSWORDS, headers=headers)
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_local_password_change_replaces_session_without_workspace(
    db_session, monkeypatch
):
    monkeypatch.setattr(auth_depends, "AUTH_PROVIDER", "local")
    monkeypatch.setattr(auth_routes, "capture_event", lambda **kwargs: None)
    user = await db_session.create_user_with_email(
        email="change@example.com",
        password_hash=hash_password(PASSWORDS["current_password"]),
    )
    token = create_jwt_token(user.id, user.email)
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(
        transport=ASGITransport(app=_make_test_app()), base_url="http://test"
    ) as client:
        missing_password = await client.post(
            "/auth/change-password",
            headers=headers,
            json={"current_password": PASSWORDS["current_password"]},
        )
        assert missing_password.status_code == 422
        assert PASSWORDS["current_password"] not in missing_password.text

        for invalid in (
            {"current_password": "incorrect password"},
            {"current_password": "x" * 73},
            {"new_password": "short"},
            {"new_password": "é" * 37},
            {"new_password": PASSWORDS["current_password"]},
        ):
            response = await client.post(
                "/auth/change-password", headers=headers, json=PASSWORDS | invalid
            )
            assert response.status_code == 400
            assert all(value not in response.text for value in invalid.values())

        response = await client.post(
            "/auth/change-password", headers=headers, json=PASSWORDS
        )
        assert response.status_code == 200
        assert response.json()["user"]["id"] == user.id
        assert response.json()["user"]["organization_id"] is None
        assert all(value not in response.text for value in PASSWORDS.values())
        updated = await db_session.get_user_by_id(user.id)
        assert verify_password(PASSWORDS["new_password"], updated.password_hash)
        assert await db_session.change_user_password(user.id, 0, "stale") is None

        assert (await client.get("/auth/me", headers=headers)).status_code == 401
        refreshed = {"Authorization": f"Bearer {response.json()['token']}"}
        assert (await client.get("/auth/me", headers=refreshed)).status_code == 200
        old = await client.post(
            "/auth/login",
            json={"email": user.email, "password": PASSWORDS["current_password"]},
        )
        assert old.status_code == 401
        login = await client.post(
            "/auth/login",
            json={"email": user.email, "password": PASSWORDS["new_password"]},
        )
        assert login.status_code == 200
        signed_in = {"Authorization": f"Bearer {login.json()['token']}"}
        assert (await client.get("/auth/me", headers=signed_in)).status_code == 200


def test_signup_disabled_returns_403(monkeypatch):
    monkeypatch.setattr(auth_routes, "ENABLE_SIGNUP", False)
    client = TestClient(_make_test_app())

    response = client.post(
        "/auth/signup",
        json={
            "email": "user@example.com",
            "password": "password123",
            "name": "User",
        },
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Signup is disabled"}


def test_stack_mode_keeps_current_user_route_available(monkeypatch):
    monkeypatch.setattr(auth_depends, "AUTH_PROVIDER", "stack")
    app = _make_test_app()
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        id=7,
        email="user@example.com",
        selected_organization_id=42,
        provider_id="stack-user-1",
    )
    client = TestClient(app)

    response = client.get("/auth/me")

    assert response.status_code == 200
    assert response.json() == {
        "id": 7,
        "email": "user@example.com",
        "name": None,
        "organization_id": 42,
        "provider_id": "stack-user-1",
    }
