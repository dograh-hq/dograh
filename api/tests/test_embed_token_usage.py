import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.db.embed_token_client import EmbedReservation, EmbedUsageUnavailable
from api.db.models import OrganizationModel, UserModel, WorkflowModel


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


@pytest.fixture
async def disabled_embed(test_engine, monkeypatch):
    """Commit the setup so competing transactions see the same disabled token."""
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
        original, _ = await db_client.publish_embed_token(
            workflow.id, org.id, users[0].id, authorize_creation=AsyncMock()
        )
        assert await db_client.deactivate_workflow_embed_tokens(workflow.id, org.id)
        yield workflow.id, org.id, users[1:], original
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


@pytest.mark.asyncio
async def test_concurrent_owner_rotation_creates_one_secret(disabled_embed):
    workflow_id, org_id, users, original = disabled_embed
    charge = AsyncMock()

    async def publish(user):
        return await db_client.publish_embed_token(
            workflow_id, org_id, user.id, authorize_creation=charge
        )

    async with asyncio.timeout(5):
        results = await asyncio.gather(*(publish(user) for user in users))
    assert sum(created for _, created in results) == 1
    charge.assert_awaited_once()
    assert results[0][0].token == results[1][0].token != original.token
    assert not await db_client.deactivate_workflow_embed_tokens(workflow_id, org_id + 1)
    assert len(await db_client.get_embed_tokens_by_workflow(workflow_id, org_id)) == 1
    assert await db_client.deactivate_workflow_embed_tokens(workflow_id, org_id)
    assert not await db_client.get_embed_tokens_by_workflow(workflow_id, org_id)


@pytest.mark.asyncio
async def test_disable_waits_for_rotation_and_revokes_new_secret(disabled_embed):
    workflow_id, org_id, users, original = disabled_embed
    rotating = asyncio.Event()
    async with (
        db_client.async_session() as publisher,
        db_client.async_session() as disabler,
    ):
        publisher_pid = await publisher.scalar(select(func.pg_backend_pid()))
        disabler_pid = await disabler.scalar(select(func.pg_backend_pid()))

        async def hold_rotation():
            # Let disable start only after publish has locked the workflow. Wait
            # for actual lock contention before allowing the new token to commit.
            rotating.set()
            blockers = select(func.pg_blocking_pids(disabler_pid))
            while publisher_pid not in await publisher.scalar(blockers):
                await asyncio.sleep(0.01)

        with patch.object(
            db_client, "async_session", side_effect=[publisher, disabler]
        ):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                rotation = tasks.create_task(
                    db_client.publish_embed_token(
                        workflow_id,
                        org_id,
                        users[0].id,
                        authorize_creation=hold_rotation,
                    )
                )
                await rotating.wait()
                disable = tasks.create_task(
                    db_client.deactivate_workflow_embed_tokens(workflow_id, org_id)
                )

    token, created = rotation.result()
    assert created and token.token != original.token
    assert disable.result()
    assert not await db_client.get_embed_tokens_by_workflow(workflow_id, org_id)


@pytest.mark.parametrize("mode", ["smallwebrtc", "textchat"])
async def test_reservation_and_session_follow_the_run(db_session, async_session, mode):
    org = OrganizationModel(provider_id=str(uuid.uuid4()))
    async_session.add(org)
    await async_session.flush()
    user = UserModel(provider_id=str(uuid.uuid4()), selected_organization_id=org.id)
    async_session.add(user)
    await async_session.flush()
    workflow = await db_session.create_workflow(
        name="Embed admission",
        workflow_definition={},
        user_id=user.id,
        organization_id=org.id,
    )
    token, _ = await db_session.publish_embed_token(
        authorize_creation=AsyncMock(),
        workflow_id=workflow.id,
        organization_id=org.id,
        created_by=user.id,
        usage_limit=1,
    )
    expiry = datetime.now(UTC) + timedelta(hours=1)
    reservation = EmbedReservation(
        token.id, str(uuid.uuid4()), None, "test", "https://example.test", expiry
    )
    kwargs = dict(
        name="test",
        workflow_id=workflow.id,
        mode=mode,
        user_id=user.id,
        organization_id=org.id,
        embed=reservation,
    )
    run = await db_session.create_workflow_run(**kwargs)
    assert (
        await db_session.get_embed_session_by_token(reservation.session_token)
    ).workflow_run_id == run.id
    with pytest.raises(EmbedUsageUnavailable):
        await db_session.create_workflow_run(**kwargs)
    deadline = run.voice_recovery_at
    assert (deadline == expiry) == (mode == "smallwebrtc")
    assert not await db_session.close_unstarted_session(
        run.id, org.id + 1, expected_deadline=deadline
    )
    assert await db_session.close_unstarted_session(
        run.id, org.id, expected_deadline=deadline
    )
    assert not await db_session.close_unstarted_session(
        run.id, org.id, expected_deadline=deadline
    )
    await async_session.refresh(token)
    assert token.usage_count == 0
    assert (
        await db_session.get_embed_session_by_token(reservation.session_token) is None
    )
