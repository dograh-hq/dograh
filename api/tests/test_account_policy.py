"""The deployment boundary must work with the private package absent."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from api.services import account_policy as policy
from api.services.content_access import record_access, record_runs

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def provider_cache():
    clear = policy._provider.cache_clear
    clear()
    yield
    clear()


async def test_customer_install_never_imports_hosted_policy(monkeypatch):
    load = Mock(side_effect=AssertionError("Unexpected private import"))
    monkeypatch.setattr(policy, "DEPLOYMENT_MODE", "oss")
    monkeypatch.setattr(policy, "import_module", load)
    await policy.start()
    await policy.require_session({}, None)
    await policy.require_provisioning("local", "team")
    await policy.require_creator(None, 1)
    await policy.consume("content", 1)
    await policy.stop()
    load.assert_not_called()


async def test_missing_hosted_policy_prevents_startup(monkeypatch):
    monkeypatch.setattr(policy, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(policy, "import_module", Mock(side_effect=ModuleNotFoundError))
    with pytest.raises(ModuleNotFoundError):
        await policy.start()


async def test_creator_is_bound_to_stored_ids(monkeypatch):
    monkeypatch.setattr(policy, "DEPLOYMENT_MODE", "saas")
    adapter = AsyncMock()
    monkeypatch.setattr(policy, "_provider", lambda: adapter)
    monkeypatch.setattr(
        policy.db_client,
        "get_organization_by_id",
        AsyncMock(return_value=SimpleNamespace(provider_id="team")),
    )
    owner = SimpleNamespace(id=3, provider_id="user")
    for creator in (None, 2):
        with pytest.raises(HTTPException) as denied:
            await policy.require_creator(creator, 1, owner=owner)
        assert denied.value.status_code == 403
    adapter.authorize.assert_not_awaited()
    await policy.require_creator(3, 1, owner=owner)
    adapter.authorize.assert_awaited_once_with(
        action="credential", user_id="user", team_id="team"
    )


async def test_content_audit_charges_each_visible_row_without_payload(monkeypatch):
    from api.services import content_access

    consume = AsyncMock()
    monkeypatch.setattr(policy, "consume", consume)
    audit = Mock()
    monkeypatch.setattr(content_access, "logger", audit)
    user = SimpleNamespace(id=4, selected_organization_id=7, api_key_id=8)
    context = SimpleNamespace(can_read_call_content=False)
    rows = [{"id": 2, "transcript": "private"}, SimpleNamespace(id=3)]
    await record_runs(user, context, rows)
    audit.bind.assert_not_called()
    context.can_read_call_content = True
    await record_runs(user, context, rows)
    consume.assert_awaited_once_with("content", 7, user=user, units=2)
    assert audit.bind.call_args.kwargs == dict(
        security_event="content_access",
        actor_user_id=4,
        api_key_id=8,
        organization_id=7,
        resource="workflow_run",
        object_ids=["2", "3"],
        action="content",
    )
    consume.side_effect = HTTPException(429)
    with pytest.raises(HTTPException):
        await record_access(user, "workflow", [12], action="export")
    audit.bind.assert_called_once()


async def test_audit_records_route_template_and_asgi_peer_only():
    from fastapi import Depends, FastAPI
    from httpx import ASGITransport, AsyncClient

    from api.services.content_access import audit_context, audit_fields

    app = FastAPI(dependencies=[Depends(audit_context)])

    @app.get("/downloads/{token}")
    async def fields():
        return audit_fields()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/downloads/sensitive?key=secret", headers={"X-Forwarded-For": "untrusted"}
        )
    assert response.json() == {
        "route": "/downloads/{token}",
        "peer_address": "127.0.0.1",
    }
    assert not audit_fields()


async def test_workspace_creation_cannot_contact_provider_before_budget(monkeypatch):
    from api.services.auth.stack_auth import stackauth

    monkeypatch.setattr(policy, "DEPLOYMENT_MODE", "saas")
    budget = AsyncMock(side_effect=HTTPException(429, "Limit"))
    monkeypatch.setattr(
        policy, "_provider", lambda: SimpleNamespace(provision_workspace=budget)
    )
    with pytest.raises(HTTPException) as denied:
        await stackauth.workspace_request(
            "POST", "/teams", {"creator_user_id": "creator"}, token=None
        )
    assert denied.value.status_code == 429
    budget.assert_awaited_once_with("creator", None)


async def test_no_public_minio_backend_in_hosted_mode(monkeypatch):
    from api.services import storage

    monkeypatch.setattr(storage, "DEPLOYMENT_MODE", "saas")
    with pytest.raises(ValueError, match="expiring"):
        storage.get_storage_for_backend(storage.StorageBackend.MINIO.value)


async def test_campaign_download_applies_hosted_budget_and_ttl(monkeypatch):
    from api.routes import campaign
    from api.utils import storage_keys

    user = SimpleNamespace(id=32, selected_organization_id=7)
    source = SimpleNamespace(id=13, source_id="campaigns/7/test.csv", source_type="csv")
    monkeypatch.setattr(
        campaign.db_client, "get_campaign", AsyncMock(return_value=source)
    )
    monkeypatch.setattr(storage_keys, "DEPLOYMENT_MODE", "saas")
    charge = AsyncMock()
    monkeypatch.setattr(policy, "consume", charge)
    sign = AsyncMock(return_value="https://example.com/signed")
    monkeypatch.setattr(campaign.storage_fs, "aget_signed_url", sign)
    result = await campaign.get_campaign_source_download_url(13, user)
    assert result.expires_in == 45
    sign.assert_awaited_once_with(source.source_id, expiration=45)
    charge.assert_awaited_once_with("signed_download", 7, user=user, units=1)
    charge.side_effect = HTTPException(429)
    with pytest.raises(HTTPException):
        await campaign.get_campaign_source_download_url(13, user)
    assert sign.await_count == 1


async def test_duplicate_charges_only_for_a_source_in_the_selected_workspace(
    db_session, monkeypatch
):
    from api.routes import workflow

    user, _ = await db_session.get_or_create_user_by_provider_id("duplicate-user")
    home = await db_session.create_organization_with_owner(
        name="Home", owner_user_id=user.id
    )
    other = await db_session.create_organization_with_owner(
        name="Other", owner_user_id=user.id
    )
    source = await db_session.create_workflow("Source", {}, user.id, home.id)
    charge = AsyncMock()
    monkeypatch.setattr(policy, "consume", charge)
    monkeypatch.setattr(workflow, "capture_tenant_event", AsyncMock())

    user.selected_organization_id = other.id
    for workflow_id in (-1, source.id):
        with pytest.raises(HTTPException) as rejected:
            await workflow.duplicate_workflow_endpoint(workflow_id, user)
        assert rejected.value.status_code == 404
    charge.assert_not_awaited()

    user.selected_organization_id = home.id
    duplicate = await workflow.duplicate_workflow_endpoint(source.id, user)
    assert duplicate["id"] != source.id
    charge.assert_awaited_once_with("workflow.create", home.id, user=user)


@pytest.mark.parametrize(
    "active,same_owner,created",
    [(True, False, False), (False, True, False), (False, False, True)],
)
async def test_embed_update_or_owner_rotation(
    monkeypatch, db_session, async_session, active, same_owner, created
):
    from uuid import uuid4

    from api.db.models import OrganizationModel, UserModel
    from api.routes import workflow_embed as route

    org = OrganizationModel(provider_id=str(uuid4()))
    async_session.add(org)
    await async_session.flush()
    user, other = [
        UserModel(provider_id=str(uuid4()), selected_organization_id=org.id)
        for _ in range(2)
    ]
    async_session.add_all([user, other])
    await async_session.flush()
    workflow = await db_session.create_workflow("Embed", {}, user.id, org.id)
    owner = user if same_owner else other
    old, _ = await db_session.publish_embed_token(
        workflow.id, org.id, owner.id, authorize_creation=AsyncMock()
    )
    if not active:
        await db_session.deactivate_workflow_embed_tokens(workflow.id, org.id)
    monkeypatch.setattr(route, "capture_tenant_event", AsyncMock())
    consume = AsyncMock()
    monkeypatch.setattr(policy, "consume", consume)
    token = await route.create_or_update_embed_token(
        workflow.id, None, route.EmbedTokenRequest(), user
    )
    assert token.is_active
    persisted = await db_session.get_embed_token_by_id(token.id)
    if created:
        consume.assert_awaited_once_with("embed.create", org.id, user=user)
        assert token.token != old.token
        assert persisted.created_by == user.id
        assert not (await db_session.get_embed_token_by_id(old.id)).is_active
    else:
        consume.assert_not_awaited()
        assert token.token == old.token
        assert persisted.created_by == owner.id


async def test_registration_charges_only_the_insert_winner(db_session, async_session):
    from uuid import uuid4

    from api.db.models import UserModel

    user = UserModel(provider_id=str(uuid4()))
    async_session.add(user)
    await async_session.flush()
    team = str(uuid4())
    check = AsyncMock()
    for created in (True, False):
        _, inserted = await db_session.get_or_create_organization_by_provider_id(
            team, user.id, authorize_registration=check
        )
        assert inserted is created
    check.assert_awaited_once()


async def test_invalid_default_key_never_reserves_workspace(
    db_session, async_session, db_connection, monkeypatch
):
    from uuid import uuid4

    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from api.db.models import OrganizationModel, UserModel

    team = str(uuid4())
    user = UserModel(provider_id=str(uuid4()))
    async_session.add(user)
    await async_session.flush()
    monkeypatch.setattr(
        db_session,
        "async_session",
        async_sessionmaker(db_connection, join_transaction_mode="create_savepoint"),
    )
    check = AsyncMock()
    monkeypatch.setattr(
        "api.db.organization_client.generate_api_key",
        lambda: ("unused", None, "prefix"),
    )
    with pytest.raises(IntegrityError):
        await db_session.get_or_create_organization_by_provider_id(
            team, user.id, authorize_registration=check
        )
    check.assert_not_awaited()
    remaining = await async_session.scalar(
        select(OrganizationModel.id).where(OrganizationModel.provider_id == team)
    )
    assert remaining is None
