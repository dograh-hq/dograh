from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from loguru import logger
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.routes import public_download, s3_signed_url, superuser
from api.services.auth import depends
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


@pytest.mark.parametrize("success", [True, False])
async def test_impersonation_records_actor_and_target_without_tokens(
    monkeypatch, audit_log, success
):
    target = str(uuid4())
    impersonate = AsyncMock(
        return_value={
            "access_token": "private-access",
            "refresh_token": "private-refresh",
        }
    )
    monkeypatch.setattr(superuser.stackauth, "impersonate", impersonate)
    request = superuser.ImpersonateRequest(provider_user_id=target)
    actor = SimpleNamespace(id=27)
    if success:
        assert (
            await superuser.impersonate(request, actor)
        ).access_token == "private-access"
    else:
        impersonate.side_effect = StackAuthSessionError("private-error")
        with pytest.raises(HTTPException) as exc:
            await superuser.impersonate(request, actor)
        assert exc.value.status_code == 502
    assert len(audit_log) == 1
    event = audit_log[0]
    assert event["security_event"] == "superuser_impersonation"
    assert event["actor_user_id"] == 27
    assert event["target_provider_id"] == target
    assert event["outcome"] == ("issued" if success else "failed")
    assert "private-" not in str(audit_log)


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
