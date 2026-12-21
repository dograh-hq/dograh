import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest

from api.db.models import OrganizationModel, UserModel


@pytest.mark.asyncio
async def test_reserve_embed_token_usage_enforces_limit_and_org_scope(
    db_session, async_session
):
    suffix = uuid.uuid4().hex
    organization = OrganizationModel(provider_id=f"embed-usage-org-{suffix}")
    async_session.add(organization)
    await async_session.flush()

    user = UserModel(
        provider_id=f"embed-usage-user-{suffix}",
        selected_organization_id=organization.id,
    )
    async_session.add(user)
    await async_session.flush()

    workflow = await db_session.create_workflow(
        name="Embed usage reservation test",
        workflow_definition={},
        user_id=user.id,
        organization_id=organization.id,
    )
    embed_token, _ = await db_session.publish_embed_token(
        authorize_creation=AsyncMock(),
        workflow_id=workflow.id,
        organization_id=organization.id,
        created_by=user.id,
        usage_limit=1,
    )

    assert not await db_session.reserve_embed_token_usage(
        embed_token.id, organization.id + 1
    )
    assert await db_session.reserve_embed_token_usage(embed_token.id, organization.id)
    assert not await db_session.reserve_embed_token_usage(
        embed_token.id, organization.id
    )

    await async_session.refresh(embed_token)
    assert embed_token.usage_count == 1


@pytest.mark.asyncio
async def test_concurrent_owner_rotation_creates_one_secret(test_engine, monkeypatch):
    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from api.db import db_client
    from api.db.models import WorkflowModel

    sessions = async_sessionmaker(test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", sessions)
    async with sessions() as session:
        org = OrganizationModel(provider_id=str(uuid.uuid4()))
        users = [UserModel(provider_id=str(uuid.uuid4())) for _ in range(3)]
        session.add_all([org, *users])
        await session.flush()
        workflow = WorkflowModel(
            name="Concurrent embeds", user_id=users[0].id, organization_id=org.id
        )
        session.add(workflow)
        await session.commit()

    try:
        charge = AsyncMock()

        async def publish(user):
            return await db_client.publish_embed_token(
                workflow.id, org.id, user.id, authorize_creation=charge
            )

        original, _ = await publish(users[0])
        assert await db_client.deactivate_workflow_embed_tokens(workflow.id, org.id)
        charge.reset_mock()
        results = await asyncio.gather(publish(users[1]), publish(users[2]))
        assert sum(created for _, created in results) == 1
        charge.assert_awaited_once()
        assert results[0][0].token == results[1][0].token != original.token
        assert not await db_client.deactivate_workflow_embed_tokens(
            workflow.id, org.id + 1
        )
        assert (
            len(await db_client.get_embed_tokens_by_workflow(workflow.id, org.id)) == 1
        )
        assert await db_client.deactivate_workflow_embed_tokens(workflow.id, org.id)
        assert not await db_client.get_embed_tokens_by_workflow(workflow.id, org.id)
    finally:
        async with sessions() as session:
            await session.execute(
                delete(WorkflowModel).where(WorkflowModel.id == workflow.id)
            )
            await session.execute(
                delete(UserModel).where(UserModel.id.in_([u.id for u in users]))
            )
            await session.execute(
                delete(OrganizationModel).where(OrganizationModel.id == org.id)
            )
            await session.commit()
