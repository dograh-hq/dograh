"""Deleting a workspace disables access, retaining the workspace and its contents."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db.models import (
    OrganizationModel,
    WorkflowModel,
    WorkflowRunModel,
    organization_users_association,
)
from api.routes.workspace import router
from api.services.auth import depends as auth
from api.services.membership import service

PATH = "/organizations/current"


@pytest.fixture
async def client(db_session, db_connection, monkeypatch):
    monkeypatch.setattr(
        db_session,
        "async_session",
        async_sessionmaker(
            bind=db_connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        ),
    )
    monkeypatch.setattr(auth, "AUTH_PROVIDER", "local")
    monkeypatch.setattr(service, "AUTH_PROVIDER", "local")
    monkeypatch.setattr(auth, "decode_jwt_token", lambda token: {"sub": token})
    monkeypatch.setattr(auth, "ensure_organization_bootstrapped", AsyncMock())
    monkeypatch.setattr(
        service.call_concurrency, "get_org_active_calls", AsyncMock(return_value=0)
    )
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


async def workspace(db, owner, name):
    org = await db.create_organization_with_owner(name=name, owner_user_id=owner.id)
    await db.update_user_selected_organization(owner.id, org.id)
    return org


def headers(user):
    return {"Authorization": f"Bearer {user.id}"}


async def delete(client, user, org, name=None):
    return await client.request(
        "DELETE",
        PATH,
        headers=headers(user),
        json={
            "organization_id": org.id,
            "confirmation_name": name or org.name,
        },
    )


async def test_soft_delete_retains_data_and_blocks_access(
    client, db_session, async_session
):
    db = db_session
    owner, _ = await db.get_or_create_user_by_provider_id("owner")
    member, _ = await db.get_or_create_user_by_provider_id("member")
    other = await workspace(db, owner, "Other")
    org = await workspace(db, owner, "Support")
    await db.add_organization_member(member.id, org.id, "viewer")
    await db.update_user_selected_organization(member.id, org.id)
    _, key = await db.create_api_key(org.id, "Key", owner.id)
    _, other_key = await db.create_api_key(other.id, "Other key", owner.id)
    await db.create_organization_invitation(
        organization_id=org.id,
        email="new@example.com",
        role="viewer",
        token_hash="test-hash",
        invited_by_user_id=owner.id,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    workflow = await db.create_workflow("Agent", {}, owner.id, org.id)
    run = await db.create_workflow_run(
        "Call", workflow.id, "webrtc", owner.id, organization_id=org.id
    )
    await db.update_workflow_run(
        run.id,
        is_completed=True,
        state="completed",
        recording_url="recordings/sample.wav",
    )
    public_token = await db.ensure_public_access_token(run.id)
    embed, _ = await db.publish_embed_token(
        workflow.id, org.id, owner.id, authorize_creation=AsyncMock()
    )
    await db.create_embed_session("embed-session", embed.id, run.id)

    response = await delete(client, owner, org)
    assert response.status_code == 204, response.text
    assert (await async_session.get(OrganizationModel, org.id)).deleted_at is not None
    assert (await async_session.get(WorkflowModel, workflow.id)).name == "Agent"
    assert (
        await async_session.get(WorkflowRunModel, run.id)
    ).recording_url == "recordings/sample.wav"
    members = organization_users_association.c
    assert set(
        await async_session.scalars(
            select(members.user_id).where(members.organization_id == org.id)
        )
    ) == {owner.id, member.id}

    assert (await db.get_user_by_id(owner.id)).selected_organization_id == other.id
    assert (await db.get_user_by_id(member.id)).selected_organization_id is None
    assert [m.organization_id for m in await db.list_user_memberships(owner.id)] == [
        other.id
    ]
    assert await db.get_membership_role(owner.id, org.id) is None
    assert not await db.is_user_member_of_organization(member.id, org.id)
    assert await db.validate_api_key(key) is None
    assert await db.validate_api_key(other_key) is not None
    assert await db.get_open_invitation_by_token_hash("test-hash") is None
    assert await db.get_workflow_run_by_public_token(public_token) is None
    assert await db.get_embed_token_by_token(embed.token) is None
    assert await db.get_embed_session_by_token("embed-session") is None
    with pytest.raises(ValueError):
        await db.create_workflow_run(
            "Call", workflow.id, "webrtc", owner.id, organization_id=org.id
        )
    with pytest.raises(HTTPException) as exc:
        await service.switch_workspace(owner, org.id)
    assert exc.value.status_code == 404


async def test_retained_phone_route_and_queued_webhook_are_inactive(client, db_session):
    db = db_session
    owner, _ = await db.get_or_create_user_by_provider_id("owner")
    org = await workspace(db, owner, "Support")
    workflow = await db.create_workflow("Agent", {}, owner.id, org.id)
    config = await db.create_telephony_configuration(
        org.id, "Twilio", "twilio", {"account_sid": "AC-test"}
    )
    phone = await db.create_phone_number(
        org.id, config.id, "+15551234567", inbound_workflow_id=workflow.id
    )
    route = ("twilio", "account_sid", "AC-test", phone.address)
    run = await db.create_workflow_run(
        "Call", workflow.id, "webrtc", owner.id, organization_id=org.id
    )
    await db.update_workflow_run(run.id, is_completed=True, state="completed")
    delivery, _ = await db.create_webhook_delivery(
        run.id,
        org.id,
        "https://example.com/webhook",
        {},
        max_attempts=3,
        webhook_node_id="hook",
    )
    assert await db.find_inbound_route_by_account(*route, organization_id=org.id)
    assert delivery.id in [d.id for d in await db.get_due_webhook_deliveries()]

    assert (await delete(client, owner, org)).status_code == 204
    assert (
        await db.find_inbound_route_by_account(*route, organization_id=org.id) is None
    )
    assert (await db.get_phone_number(phone.id)).inbound_workflow_id == workflow.id
    assert delivery.id not in [d.id for d in await db.get_due_webhook_deliveries()]
    assert await db.claim_webhook_delivery(delivery.id, lease_seconds=60) is None
    assert (await db.get_webhook_delivery(delivery.id)).status == "pending"


async def test_requires_signed_in_owner_and_current_id_and_name(client, db_session):
    owner, _ = await db_session.get_or_create_user_by_provider_id("owner")
    admin, _ = await db_session.get_or_create_user_by_provider_id("admin")
    previous = await workspace(db_session, owner, "Same")
    org = await workspace(db_session, owner, "Same")
    await db_session.add_organization_member(admin.id, org.id, "admin")
    await db_session.update_user_selected_organization(admin.id, org.id)
    _, key = await db_session.create_api_key(org.id, "Key", owner.id)
    assert (await delete(client, admin, org)).status_code == 403
    assert (
        await client.request(
            "DELETE",
            PATH,
            headers={"X-API-Key": key},
            json={
                "organization_id": org.id,
                "confirmation_name": org.name,
            },
        )
    ).status_code == 403
    assert (await delete(client, owner, previous)).status_code == 409
    assert (await delete(client, owner, org, "same")).status_code == 409
    assert len(await db_session.list_user_memberships(owner.id)) == 2


async def test_active_calls_and_campaigns_block_deletion(client, db_session):
    owner, _ = await db_session.get_or_create_user_by_provider_id("owner")
    org = await workspace(db_session, owner, "Support")
    active = service.call_concurrency.get_org_active_calls
    active.return_value = 1
    assert (await delete(client, owner, org)).status_code == 409
    active.return_value = 0
    workflow = await db_session.create_workflow("Agent", {}, owner.id, org.id)
    campaign = await db_session.create_campaign(
        "Campaign", workflow.id, "csv", "source", owner.id, org.id
    )
    await db_session.update_campaign_state(campaign.id, "running", org.id)
    assert (await delete(client, owner, org)).status_code == 409
    await db_session.update_campaign_state(campaign.id, "paused", org.id)
    assert (await delete(client, owner, org)).status_code == 204
    assert (await db_session.get_user_by_id(owner.id)).selected_organization_id is None


async def test_stack_team_survives_and_cannot_reopen_deleted_workspace(
    client, db_session, monkeypatch
):
    owner, _ = await db_session.get_or_create_user_by_provider_id("stack-user")
    org = await workspace(db_session, owner, "Support")
    monkeypatch.setattr(auth, "AUTH_PROVIDER", "stack")
    monkeypatch.setattr(service, "AUTH_PROVIDER", "stack")
    monkeypatch.setattr(auth, "ensure_signup_grant", AsyncMock())
    monkeypatch.setattr(auth, "identify_account", lambda *a, **kw: None)
    monkeypatch.setattr(
        auth.stackauth,
        "get_user",
        AsyncMock(
            return_value={
                "id": owner.provider_id,
                "selected_team_id": org.provider_id,
            }
        ),
    )
    remote = AsyncMock()
    monkeypatch.setattr(auth.stackauth, "workspace_request", remote)
    assert (await delete(client, owner, org)).status_code == 204
    remote.assert_awaited_once_with(
        "PATCH", "/users/me", {"selected_team_id": None}, token=f"Bearer {owner.id}"
    )
    auth.ensure_organization_bootstrapped.reset_mock()
    # A stale Stack session still selects the retained team.
    assert (await client.get(PATH, headers=headers(owner))).status_code == 403
    access = await client.get("/user/access", headers=headers(owner))
    assert access.status_code == 200, access.text
    assert access.json()["workspace"] is None
    assert access.json()["workspaces"] == []
    assert access.json()["deleted_stack_team_ids"] == [org.provider_id]
    auth.ensure_organization_bootstrapped.assert_not_awaited()
    assert await db_session.get_membership_role(owner.id, org.id) is None


@pytest.mark.parametrize(
    ("rental", "expected_status"),
    [
        ({"idempotency_key": "retry-this", "status": "purchasing"}, 409),
        ({"rental_id": "live", "status": "active"}, 409),
        ({"rental_id": "pending-release", "status": "releasing"}, 409),
        ({"rental_id": "ended", "status": "released"}, 204),
        ({"rental_id": "refused", "status": "failed"}, 204),
    ],
)
async def test_workspace_must_remain_accessible_until_rentals_end(
    client, db_session, rental, expected_status
):
    owner, _ = await db_session.get_or_create_user_by_provider_id("rental-owner")
    org = await workspace(db_session, owner, "Support")
    config = await db_session.create_telephony_configuration(
        org.id, "Managed", "plivo", {"managed_by": "dograh-mps"}
    )
    await db_session.create_phone_number(
        org.id,
        config.id,
        "+15551234567",
        is_active=False,
        extra_metadata={"provider": {"rental": rental}},
    )
    response = await delete(client, owner, org)
    assert response.status_code == expected_status
    if expected_status == 409:
        assert "rented phone numbers" in response.json()["detail"]
        assert await db_session.is_user_member_of_organization(owner.id, org.id)
    else:
        assert (
            await db_session.reserve_number_purchase(
                org.id, config.id, "+15551111111", "new-purchase", None, allow_new=True
            )
            is None
        )
