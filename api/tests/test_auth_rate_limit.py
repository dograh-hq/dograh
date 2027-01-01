import hashlib
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.asyncio import Redis

import api.routes.auth as auth_routes
from api.constants import (
    AUTH_LOGIN_EMAIL_MAX_ATTEMPTS,
    AUTH_LOGIN_IP_MAX_ATTEMPTS,
    AUTH_SIGNUP_IP_MAX_ATTEMPTS,
)
from api.routes.auth import router
from api.services.auth.rate_limit import (
    AuthRateLimiter,
    AuthRateLimitUnavailable,
    RateLimitResult,
    get_auth_rate_limiter,
)


class FakeRateLimiter:
    def __init__(self, *, retry_after_seconds: int = 42):
        self.counts: dict[str, int] = {}
        self.calls: list[tuple[str, int, int]] = []
        self.resets: list[str] = []
        self.unavailable = False
        self.retry_after_seconds = retry_after_seconds

    async def hit(self, key: str, *, limit: int, window_seconds: int):
        self.calls.append((key, limit, window_seconds))
        if self.unavailable:
            raise AuthRateLimitUnavailable("down")
        count = self.counts.get(key, 0) + 1
        self.counts[key] = count
        if count <= limit:
            return RateLimitResult(allowed=True)
        return RateLimitResult(
            allowed=False, retry_after_seconds=self.retry_after_seconds
        )

    async def reset(self, key: str) -> None:
        if self.unavailable:
            raise AuthRateLimitUnavailable("down")
        self.resets.append(key)
        self.counts.pop(key, None)


def _make_client(limiter) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_auth_rate_limiter] = lambda: limiter
    return TestClient(app)


def _login(client: TestClient, *, email="user@example.com", password="wrong-password"):
    return client.post(
        "/auth/login",
        json={"email": email, "password": password},
    )


def _signup(client: TestClient, *, email="new@example.com"):
    return client.post(
        "/auth/signup",
        json={"email": email, "password": "password123", "name": "New User"},
    )


def test_login_throttles_repeated_failures_by_email_and_ip(monkeypatch):
    limiter = FakeRateLimiter()
    client = _make_client(limiter)
    user = SimpleNamespace(
        id=1,
        email="user@example.com",
        password_hash="hash",
        selected_organization_id=2,
        provider_id="provider-1",
        password_version=0,
    )
    get_user = AsyncMock(return_value=user)
    monkeypatch.setattr(auth_routes.db_client, "get_user_by_email", get_user)
    monkeypatch.setattr(auth_routes, "verify_password", lambda password, hashed: False)

    for _ in range(AUTH_LOGIN_EMAIL_MAX_ATTEMPTS):
        response = _login(client, email="User@Example.com")
        assert response.status_code == 401

    blocked = _login(client, email="User@Example.com")

    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "42"
    assert blocked.json() == {"detail": "Too many login attempts. Try again later."}
    assert get_user.await_count == AUTH_LOGIN_EMAIL_MAX_ATTEMPTS
    email_key = f"auth:login:email:{hashlib.sha256(b'user@example.com').hexdigest()}"
    assert any(key == email_key for key, _, _ in limiter.calls)
    assert all("user@example.com" not in key for key, _, _ in limiter.calls)
    assert limiter.resets == []


def test_successful_login_clears_email_failures(monkeypatch):
    limiter = FakeRateLimiter()
    client = _make_client(limiter)
    user = SimpleNamespace(
        id=7,
        email="user@example.com",
        password_hash="hash",
        selected_organization_id=42,
        provider_id="provider-7",
        password_version=0,
    )
    monkeypatch.setattr(
        auth_routes.db_client, "get_user_by_email", AsyncMock(return_value=user)
    )
    monkeypatch.setattr(
        auth_routes,
        "verify_password",
        lambda password, hashed: password == "correct-horse",
    )
    monkeypatch.setattr(
        auth_routes,
        "create_jwt_token",
        lambda user_id, email, password_version=0: "token",
    )
    monkeypatch.setattr(auth_routes, "capture_event", lambda **kwargs: None)

    async def _tenant_properties(organization_id):
        return {"organization_id": organization_id}

    monkeypatch.setattr(auth_routes, "tenant_properties", _tenant_properties)

    for _ in range(AUTH_LOGIN_EMAIL_MAX_ATTEMPTS - 1):
        assert _login(client).status_code == 401

    success = _login(client, password="correct-horse")

    assert success.status_code == 200
    assert success.json()["token"] == "token"
    assert len(limiter.resets) == 1

    for _ in range(AUTH_LOGIN_EMAIL_MAX_ATTEMPTS):
        assert _login(client).status_code == 401
    assert _login(client).status_code == 429


def test_login_throttles_by_ip_across_accounts(monkeypatch):
    limiter = FakeRateLimiter()
    client = _make_client(limiter)
    monkeypatch.setattr(
        auth_routes.db_client, "get_user_by_email", AsyncMock(return_value=None)
    )

    for index in range(AUTH_LOGIN_IP_MAX_ATTEMPTS):
        response = _login(client, email=f"user{index}@example.com")
        assert response.status_code == 401

    blocked = _login(client, email="another@example.com")

    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "42"
    assert limiter.counts["auth:login:ip:testclient"] == AUTH_LOGIN_IP_MAX_ATTEMPTS + 1


def test_signup_throttles_by_ip(monkeypatch):
    limiter = FakeRateLimiter()
    client = _make_client(limiter)
    monkeypatch.setattr(auth_routes, "ENABLE_SIGNUP", True)
    get_user = AsyncMock(return_value=SimpleNamespace(id=1))
    monkeypatch.setattr(auth_routes.db_client, "get_user_by_email", get_user)

    for index in range(AUTH_SIGNUP_IP_MAX_ATTEMPTS):
        response = _signup(client, email=f"new{index}@example.com")
        assert response.status_code == 409

    blocked = _signup(client, email="blocked@example.com")

    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "42"
    assert blocked.json() == {"detail": "Too many signup attempts. Try again later."}
    assert get_user.await_count == AUTH_SIGNUP_IP_MAX_ATTEMPTS
    assert limiter.calls[0][0] == "auth:signup:ip:testclient"


def test_signup_disabled_does_not_consume_rate_limit(monkeypatch):
    limiter = FakeRateLimiter()
    client = _make_client(limiter)
    monkeypatch.setattr(auth_routes, "ENABLE_SIGNUP", False)

    response = _signup(client)

    assert response.status_code == 403
    assert limiter.calls == []


def test_stack_mode_auth_routes_do_not_touch_rate_limiter(monkeypatch):
    from api.services.auth import depends as auth_depends

    limiter = FakeRateLimiter()
    client = _make_client(limiter)
    monkeypatch.setattr(auth_depends, "AUTH_PROVIDER", "stack")

    assert _login(client).status_code == 404
    assert _signup(client).status_code == 404
    assert limiter.calls == []


def test_login_fails_closed_when_rate_limit_store_unavailable(monkeypatch):
    limiter = FakeRateLimiter()
    limiter.unavailable = True
    client = _make_client(limiter)
    get_user = AsyncMock()
    monkeypatch.setattr(auth_routes.db_client, "get_user_by_email", get_user)

    response = _login(client)

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Authentication is temporarily unavailable. Try again shortly."
    }
    get_user.assert_not_awaited()


def test_signup_fails_closed_when_rate_limit_store_unavailable(monkeypatch):
    limiter = FakeRateLimiter()
    limiter.unavailable = True
    client = _make_client(limiter)
    monkeypatch.setattr(auth_routes, "ENABLE_SIGNUP", True)
    get_user = AsyncMock()
    monkeypatch.setattr(auth_routes.db_client, "get_user_by_email", get_user)

    response = _signup(client)

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Authentication is temporarily unavailable. Try again shortly."
    }
    get_user.assert_not_awaited()


def test_login_reset_failure_fails_closed(monkeypatch):
    limiter = FakeRateLimiter()
    client = _make_client(limiter)
    user = SimpleNamespace(
        id=9,
        email="user@example.com",
        password_hash="hash",
        selected_organization_id=42,
        provider_id="provider-9",
        password_version=0,
    )
    monkeypatch.setattr(
        auth_routes.db_client, "get_user_by_email", AsyncMock(return_value=user)
    )
    monkeypatch.setattr(auth_routes, "verify_password", lambda password, hashed: True)
    monkeypatch.setattr(
        auth_routes,
        "create_jwt_token",
        lambda user_id, email, password_version=0: "token",
    )
    monkeypatch.setattr(auth_routes, "capture_event", lambda **kwargs: None)

    async def _tenant_properties(organization_id):
        return {"organization_id": organization_id}

    monkeypatch.setattr(auth_routes, "tenant_properties", _tenant_properties)

    def _reset_then_fail(key, limiter=limiter):
        raise AuthRateLimitUnavailable("down")

    monkeypatch.setattr(limiter, "reset", _reset_then_fail)

    response = _login(client, password="correct-password")

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Authentication is temporarily unavailable. Try again shortly."
    }


async def test_auth_rate_limiter_enforces_fixed_window_in_redis():
    url = os.environ["REDIS_URL"]
    limiter = AuthRateLimiter(redis_url=url)
    key = f"auth:test:{uuid.uuid4().hex}"
    raw = Redis.from_url(url, decode_responses=True)
    try:
        first = await limiter.hit(key, limit=2, window_seconds=60)
        second = await limiter.hit(key, limit=2, window_seconds=60)
        ttl_ms = await raw.pttl(key)
        third = await limiter.hit(key, limit=2, window_seconds=60)

        assert first.allowed
        assert second.allowed
        assert ttl_ms > 0
        assert not third.allowed
        assert 1 <= third.retry_after_seconds <= 60

        await limiter.reset(key)
        after_reset = await limiter.hit(key, limit=2, window_seconds=60)
        assert after_reset.allowed
    finally:
        await raw.delete(key)
        await raw.aclose()
        await limiter.close()
