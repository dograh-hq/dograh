import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from loguru import logger
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.routes import public_download, s3_signed_url, superuser
from api.services.auth import depends, impersonation, stack_auth
from api.services.auth.stack_auth import StackAuthSessionError
from api.services.authz.context import resolve_auth_context
from api.utils import storage_keys


@pytest.fixture
def audit_log():
    records = []
    sink = logger.add(
        lambda m: records.append(m.record["extra"]),
        filter=lambda r: "security_event" in r["extra"],
    )
    try:
        yield records
    finally:
        logger.remove(sink)


@pytest.mark.parametrize("authorization", [None, "Bearer test"])
async def test_platform_privileges_refuse_key_before_auth(monkeypatch, authorization):
    authenticate = AsyncMock()
    monkeypatch.setattr(depends, "get_user", authenticate)
    with pytest.raises(HTTPException) as exc:
        await depends.get_superuser(authorization, "workspace-key")
    assert exc.value.status_code == 403
    authenticate.assert_not_awaited()


async def test_only_superuser_sessions_have_platform_privileges(monkeypatch):
    user = SimpleNamespace(is_superuser=True)
    monkeypatch.setattr(depends, "get_user", AsyncMock(return_value=user))
    assert await depends.get_superuser("Bearer test") is user
    user.is_superuser = False
    with pytest.raises(HTTPException) as exc:
        await depends.get_superuser("Bearer test")
    assert exc.value.status_code == 403


_ORIGIN = "https://eu.example.com"
_VERIFIER = "v" * 43
_SERVER_HEADERS = {"Authorization": "Bearer " + "s" * 32}


@pytest.fixture
async def handoff(monkeypatch):
    monkeypatch.setattr(impersonation, "AUTH_PROVIDER", "stack")
    monkeypatch.setattr(impersonation, "STACK_AUTH_PROJECT_ID", "project")
    monkeypatch.setattr(impersonation, "IMPERSONATION_EXCHANGE_SECRET", "s" * 32)
    monkeypatch.setattr(
        impersonation,
        "IMPERSONATION_ALLOWED_ORIGINS",
        {_ORIGIN, "https://in.example.com"},
    )
    session = AsyncMock(
        return_value={
            "refresh_token": "private-refresh",
            "access_token": "private-access",
        }
    )
    monkeypatch.setattr(impersonation.stackauth, "impersonate", session)
    actor = SimpleNamespace(id=27, is_superuser=True)
    monkeypatch.setattr(depends, "get_user", AsyncMock(return_value=actor))
    monkeypatch.setattr(
        impersonation.db_client, "get_user_by_id", AsyncMock(return_value=actor)
    )
    app = FastAPI()
    app.include_router(superuser.router)
    # Exercise the real Redis commands, cleaning up only grants issued in this test.
    keys: list[str] = []
    async with (
        impersonation._store() as redis,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        try:
            yield SimpleNamespace(
                client=client, session=session, redis=redis, keys=keys, actor=actor
            )
        finally:
            if keys:
                await redis.delete(*keys)


def _request():
    return {
        "destination": _ORIGIN,
        "challenge": hashlib.sha256(_VERIFIER.encode()).hexdigest(),
        "provider_user_id": str(uuid4()),
    }


async def _authorize(handoff, body):
    response = await handoff.client.post(
        "/superuser/impersonate", json=body, headers={"Authorization": "Bearer admin"}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"code"}
    assert not handoff.session.called
    code = response.json()["code"]
    key = impersonation._key(code, body["destination"], body["challenge"])
    handoff.keys.append(key)
    assert 0 < await handoff.redis.ttl(key) <= 30
    stored = await handoff.redis.get(key)
    assert stored is not None
    assert code not in key + stored
    assert _VERIFIER not in key + stored
    return {
        "code": code,
        "verifier": _VERIFIER,
        "destination": _ORIGIN,
        "project_id": "project",
    }


async def _redeem(handoff, grant, headers=_SERVER_HEADERS):
    return await handoff.client.post(
        "/superuser/impersonate/redeem", json=grant, headers=headers
    )


async def test_concurrent_impersonation_redemptions_create_one_session(handoff):
    body = _request()
    grant = await _authorize(handoff, body)
    async with asyncio.timeout(10):
        responses = await asyncio.gather(*(_redeem(handoff, grant) for _ in range(8)))
    assert sorted(response.status_code for response in responses) == [200] + [403] * 7
    handoff.session.assert_awaited_once_with(body["provider_user_id"])
    assert not await handoff.redis.exists(handoff.keys[0])


@pytest.mark.parametrize("success", [True, False])
async def test_impersonation_records_actor_and_target_without_tokens(
    handoff, audit_log, success
):
    body = _request()
    grant = await _authorize(handoff, body)
    if not success:
        handoff.session.side_effect = StackAuthSessionError("private-error")
    result = await _redeem(handoff, grant)
    if success:
        assert result.json() == {"refresh_token": "private-refresh"}
        assert result.headers["cache-control"] == "no-store"
    else:
        assert result.status_code == 502
        assert "private-error" not in result.text
    assert (await _redeem(handoff, grant)).status_code == 403
    handoff.session.assert_awaited_once_with(body["provider_user_id"])
    assert [event["outcome"] for event in audit_log] == [
        "authorized",
        "issued" if success else "failed",
    ]
    for event in audit_log:
        assert event["security_event"] == "superuser_impersonation"
        assert event["actor_user_id"] == 27
        assert event["target_provider_id"] == body["provider_user_id"]
    assert "private-" not in str(audit_log)
    assert grant["code"] not in str(audit_log)
    assert _VERIFIER not in str(audit_log)


async def test_impersonation_requires_browser_destination_project_and_server(handoff):
    grant = await _authorize(handoff, _request())
    for headers in [{}, {"Authorization": "Bearer admin"}]:
        assert (await _redeem(handoff, grant, headers)).status_code == 403
    for invalid in [
        {"code": "x" * 43},
        {"verifier": "x" * 43},
        {"destination": "https://in.example.com"},
        {"destination": "https://eu.example.com.evil.test"},
        {"project_id": "other"},
    ]:
        assert (await _redeem(handoff, grant | invalid)).status_code == 403
    assert not handoff.session.called
    assert (await _redeem(handoff, grant)).status_code == 200


async def test_impersonation_rejects_expiry_and_revoked_admin(handoff):
    grant = await _authorize(handoff, _request())
    await handoff.redis.expire(handoff.keys[-1], 0)
    assert (await _redeem(handoff, grant)).status_code == 403
    grant = await _authorize(handoff, _request())
    handoff.actor.is_superuser = False
    assert (await _redeem(handoff, grant)).status_code == 403
    assert (
        await handoff.client.post("/superuser/impersonate", json=_request())
    ).status_code == 403
    assert not handoff.session.called


async def test_impersonation_redacts_validation_errors(handoff):
    grant = await _authorize(handoff, _request())
    result = await _redeem(handoff, grant | {"verifier": "private-malformed"})
    assert result.status_code == 422
    assert "private-malformed" not in result.text
    url = "/superuser/impersonate"
    invalid = _request() | {"destination": "https://evil.test"}
    assert (await handoff.client.post(url, json=invalid)).status_code == 403
    assert not handoff.session.called


@pytest.mark.parametrize(
    "setting, value",
    [
        ("IMPERSONATION_EXCHANGE_SECRET", ""),
        ("IMPERSONATION_EXCHANGE_SECRET", "s" * 31),
        ("AUTH_PROVIDER", "local"),
        ("STACK_AUTH_PROJECT_ID", None),
    ],
)
async def test_impersonation_requires_stack_and_server_key(
    handoff, monkeypatch, setting, value
):
    grant = await _authorize(handoff, _request())
    monkeypatch.setattr(impersonation, setting, value)
    assert (await _redeem(handoff, grant)).status_code == 503
    url = "/superuser/impersonate"
    assert (await handoff.client.post(url, json=_request())).status_code == 503
    assert not handoff.session.called


@pytest.mark.parametrize(
    "session", [None, {"access_token": "private"}, {"refresh_token": ""}]
)
async def test_bad_stack_response_consumes_grant_without_returning_credentials(
    handoff, session
):
    grant = await _authorize(handoff, _request())
    handoff.session.return_value = session
    result = await _redeem(handoff, grant)
    assert result.status_code == 502
    assert "private" not in result.text
    assert (await _redeem(handoff, grant)).status_code == 403
    handoff.session.assert_awaited_once()


@pytest.mark.parametrize(
    "method, operation, error",
    [
        ("post", "impersonate", StackAuthSessionError),
        ("get", "find_users_by_email", stack_auth.StackAuthUserSearchError),
    ],
)
async def test_stack_handoff_requests_reject_redirects_and_timeouts(
    monkeypatch, method, operation, error
):
    monkeypatch.setenv("STACK_AUTH_API_URL", "https://auth.example")
    session = MagicMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(stack_auth.aiohttp, "ClientSession", lambda: session)
    request = getattr(session, method)
    request.return_value.__aenter__.return_value.status = 307
    call = getattr(stack_auth.StackAuth(), operation)
    with pytest.raises(error):
        await call("test")
    assert request.call_args.kwargs["allow_redirects"] is False
    assert request.call_args.kwargs["timeout"].total == 10
    request.return_value.__aenter__.side_effect = TimeoutError
    with pytest.raises(error):
        await call("test")


async def test_key_keeps_its_own_workspace_even_for_platform_admin(
    db_session, db_connection, monkeypatch, audit_log
):
    db = db_session
    # Match the separate, short-lived sessions used in real requests.
    monkeypatch.setattr(
        db,
        "async_session",
        async_sessionmaker(
            bind=db_connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        ),
    )
    admin, _ = await db.get_or_create_user_by_provider_id("admin-for-tenant-test")
    async with db.async_session() as session:
        admin.is_superuser = True
        session.add(admin)
        await session.commit()
    home = await db.create_organization_with_owner(name="Home", owner_user_id=admin.id)
    other = await db.create_organization_with_owner(
        name="Other", owner_user_id=admin.id
    )
    await db.update_user_selected_organization(admin.id, home.id)
    _, secret = await db.create_api_key(home.id, "Home key", admin.id)
    workflow = await db.create_workflow("Other agent", {}, admin.id, other.id)
    run = await db.create_workflow_run(
        "Other call", workflow.id, "webrtc", admin.id, organization_id=other.id
    )
    with pytest.raises(ValueError):
        await db.update_workflow_run(
            run.id, organization_id=home.id, gathered_context={"call_id": "foreign"}
        )
    assert not (
        await db.get_workflow_run(run.id, organization_id=other.id)
    ).gathered_context
    token = await db.ensure_public_access_token(run.id)
    assert (
        await db.get_workflow_run_by_public_token(token)
    ).workflow.organization_id == other.id
    runs, _ = await db.get_workflow_runs_for_superadmin()
    assert next(r for r in runs if r["id"] == run.id)["organization_id"] == other.id

    user = await depends.get_user(x_api_key=secret)
    assert not user.is_superuser
    assert (await db.get_user_by_id(admin.id)).is_superuser
    context = await resolve_auth_context(user)
    sign = AsyncMock(return_value="https://storage.test/file")
    monkeypatch.setattr(s3_signed_url.storage_fs, "aget_signed_url", sign)
    monkeypatch.setattr(storage_keys, "DEPLOYMENT_MODE", "saas")
    for key in (
        f"campaigns/{other.id}/list.csv",
        f"transcripts/{run.id}.txt",
        f"campaigns/{home.id}/../{other.id}/list.csv",
    ):
        with pytest.raises(HTTPException) as denied:
            await s3_signed_url.get_signed_url(key=key, user=user, context=context)
        assert denied.value.status_code in (403, 400)
    sign.assert_not_awaited()
    assert sum(r["security_event"] == "storage_key_refused" for r in audit_log) == 3
    result = await s3_signed_url.get_signed_url(
        key=f"campaigns/{home.id}/list.csv",
        user=user,
        context=context,
        expires_in=86400,
    )
    assert result["expires_in"] == sign.await_args.kwargs["expiration"] == 45
    assert audit_log[-1]["api_key_id"] == user.api_key_id
    assert audit_log[-1]["object_organization_id"] == home.id
    assert secret not in str(audit_log)


@pytest.mark.parametrize(
    "artifact,key",
    [
        ("transcript", "transcripts/9.txt"),
        ("recording", "recordings/9.wav"),
        ("user_recording", "recordings/9/user.wav"),
        ("bot_recording", "recordings/9/bot.wav"),
    ],
)
async def test_public_download_is_bound_to_the_run(
    monkeypatch, audit_log, artifact, key
):
    run = SimpleNamespace(
        id=9,
        workflow=SimpleNamespace(organization_id=2),
        storage_backend="s3",
        recording_url="recordings/9.wav",
        transcript_url="transcripts/9.txt",
        extra={
            "recordings": {
                "user": "recordings/9/user.wav",
                "bot": "recordings/9/bot.wav",
            }
        },
    )
    lookup = AsyncMock(
        side_effect=lambda token: run if token == "secret-token" else None
    )
    monkeypatch.setattr(
        public_download.db_client, "get_workflow_run_by_public_token", lookup
    )
    sign = AsyncMock(return_value="https://storage.test/file")
    monkeypatch.setattr(
        public_download,
        "get_storage_for_backend",
        lambda _: SimpleNamespace(aget_signed_url=sign),
    )
    monkeypatch.setattr(storage_keys, "DEPLOYMENT_MODE", "saas")
    response = await public_download.download_workflow_artifact(
        "secret-token", artifact, False
    )
    assert response.status_code == 302
    assert response.headers["cache-control"] == "no-store"
    sign.assert_awaited_once_with(file_path=key, expiration=45, force_inline=False)
    assert audit_log[-1]["object_organization_id"] == 2
    assert "secret-token" not in str(audit_log)
    lookup.assert_awaited_once_with("secret-token")
    with pytest.raises(HTTPException) as exc:
        await public_download.download_workflow_artifact("other-token", artifact, False)
    lookup.assert_awaited_with("other-token")
    assert exc.value.status_code == 404
    run.id = 10
    with pytest.raises(HTTPException) as exc:
        await public_download.download_workflow_artifact(
            "secret-token", artifact, False
        )
    assert exc.value.status_code == 404
    sign.assert_awaited_once()
