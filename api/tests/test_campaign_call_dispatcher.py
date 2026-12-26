"""Real DB checks for dispatch claims, retry decisions and campaign completion."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.constants import CAMPAIGN_PROCESSING_CLAIM_TIMEOUT_SECONDS
from api.db import db_client
from api.db.models import (
    CampaignModel,
    OrganizationModel,
    QueuedRunModel,
    UserModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.services.call_concurrency import CallConcurrencySlot
from api.services.campaign.campaign_call_dispatcher import CampaignCallDispatcher
from api.services.campaign.campaign_retry import schedule_campaign_retry


def expired_claim_time():
    return datetime.now(UTC) - timedelta(
        seconds=CAMPAIGN_PROCESSING_CLAIM_TIMEOUT_SECONDS + 1
    )


@pytest.fixture(scope="module")
async def sessions(setup_test_database):
    engine = create_async_engine(setup_test_database)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    old_engine, old_session = db_client.engine, db_client.async_session
    db_client.engine, db_client.async_session = engine, factory
    yield factory
    db_client.engine, db_client.async_session = old_engine, old_session
    await engine.dispose()


@pytest.fixture
async def campaign_data(sessions):
    async with sessions() as session:
        org = OrganizationModel(provider_id=f"capacity-test-{uuid.uuid4().hex}")
        session.add(org)
        await session.flush()
        user = UserModel(
            provider_id=f"capacity-test-{uuid.uuid4().hex}",
            selected_organization_id=org.id,
        )
        session.add(user)
        await session.flush()
        workflow = WorkflowModel(
            name="capacity-test", user_id=user.id, organization_id=org.id
        )
        session.add(workflow)
        await session.flush()
        campaign = CampaignModel(
            name="capacity-test",
            organization_id=org.id,
            workflow_id=workflow.id,
            created_by=user.id,
            source_type="csv",
            source_id="test",
            state="running",
            rate_limit_per_second=4,
        )
        session.add(campaign)
        await session.flush()
        rows = [
            QueuedRunModel(
                campaign_id=campaign.id,
                source_uuid=f"contact-{i}",
                context_variables={"phone_number": f"+15550000{i:03}"},
                state="queued",
            )
            for i in range(10)
        ]
        session.add_all(rows)
        await session.commit()
    yield SimpleNamespace(campaign=campaign, rows=rows, org=org)
    async with sessions() as session:
        await session.execute(
            delete(WorkflowRunModel).where(WorkflowRunModel.campaign_id == campaign.id)
        )
        await session.execute(
            delete(QueuedRunModel).where(QueuedRunModel.campaign_id == campaign.id)
        )
        await session.execute(
            delete(CampaignModel).where(CampaignModel.id == campaign.id)
        )
        await session.execute(
            delete(WorkflowModel).where(WorkflowModel.id == workflow.id)
        )
        await session.execute(delete(UserModel).where(UserModel.id == user.id))
        await session.execute(
            delete(OrganizationModel).where(OrganizationModel.id == org.id)
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pause_during_sync", "has_contacts", "expected_state"),
    [
        pytest.param(False, False, "completed", id="empty"),
        pytest.param(False, True, "running", id="contacts"),
        pytest.param(True, False, "paused", id="paused-empty"),
        pytest.param(True, True, "paused", id="paused-contacts"),
    ],
)
async def test_source_sync_preserves_campaign_pause(
    campaign_data,
    sessions,
    monkeypatch,
    pause_during_sync,
    has_contacts,
    expected_state,
):
    from api.services.campaign.runner import campaign_runner_service
    from api.tasks import campaign_tasks

    campaign = campaign_data.campaign
    rows_synced = len(campaign_data.rows) if has_contacts else 0
    if not has_contacts:
        async with sessions() as session:
            await session.execute(
                delete(QueuedRunModel).where(QueuedRunModel.campaign_id == campaign.id)
            )
            await session.commit()
    await db_client.update_campaign(
        campaign_id=campaign.id, state="syncing", source_sync_status="in_progress"
    )

    async def sync_source(campaign_id):
        if pause_during_sync:
            await campaign_runner_service.pause_campaign(campaign_id)
        return rows_synced

    publisher = SimpleNamespace(publish_sync_completed=AsyncMock())
    monkeypatch.setattr(
        campaign_tasks,
        "get_sync_service",
        lambda _: SimpleNamespace(sync_source_data=sync_source),
    )
    monkeypatch.setattr(
        campaign_tasks,
        "get_campaign_event_publisher",
        AsyncMock(return_value=publisher),
    )

    await campaign_tasks.sync_campaign_source({}, campaign.id)

    saved = await db_client.get_campaign(campaign.id, campaign.organization_id)
    assert saved.state == expected_state
    assert saved.source_sync_status == "completed"
    assert saved.source_last_synced_at is not None
    assert (saved.completed_at is not None) == (expected_state == "completed")
    if expected_state == "running":
        publisher.publish_sync_completed.assert_awaited_once_with(
            campaign_id=campaign.id,
            total_rows=rows_synced,
            source_type=campaign.source_type,
            source_id=campaign.source_id,
        )
    else:
        publisher.publish_sync_completed.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_sync_waits_for_an_uncommitted_pause(campaign_data, sessions):
    campaign = campaign_data.campaign
    await db_client.update_campaign(
        campaign_id=campaign.id, state="syncing", source_sync_status="in_progress"
    )

    async with sessions() as pause_session:
        await pause_session.execute(
            update(CampaignModel)
            .where(CampaignModel.id == campaign.id)
            .values(state="paused")
        )
        pause_pid = await pause_session.scalar(text("SELECT pg_backend_pid()"))

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            completion = tasks.create_task(
                db_client.finish_campaign_source_sync(
                    campaign.id, campaign.organization_id, rows_synced=0
                )
            )
            # Wait until PostgreSQL observes contention, regardless of task timing.
            while not await pause_session.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                    "AND :pause_pid = ANY(pg_blocking_pids(pid)))"
                ),
                {"pause_pid": pause_pid},
            ):
                assert not completion.done()
                await asyncio.sleep(0.01)

            await pause_session.commit()
            assert await completion == "paused"

    saved = await db_client.get_campaign(campaign.id, campaign.organization_id)
    assert saved.state == "paused"
    assert saved.source_sync_status == "completed"
    assert saved.source_last_synced_at is not None
    assert saved.completed_at is None


@pytest.fixture
async def dispatcher(sessions, campaign_data):
    instance = CampaignCallDispatcher()
    seen = []

    async def create_run(row, campaign, slot):
        await asyncio.sleep(0.01)
        seen.append(row.id)
        async with sessions() as session:
            run = WorkflowRunModel(
                name="capacity-test",
                workflow_id=campaign.workflow_id,
                mode="ari",
                campaign_id=campaign.id,
                queued_run_id=row.id,
            )
            session.add(run)
            await session.commit()
            return run

    with (
        patch.object(instance, "get_provider_for_campaign", AsyncMock()),
        patch.object(
            instance, "acquire_concurrent_slot", AsyncMock(return_value=object())
        ),
        patch.object(instance, "dispatch_call", AsyncMock(side_effect=create_run)),
    ):
        yield instance, seen


@pytest.mark.asyncio
async def test_provider_pause_is_campaign_scoped_and_resume_allows_retrip(
    campaign_data, sessions, monkeypatch
):
    from api.services.campaign import runner

    s = campaign_data
    async with sessions() as session:
        other = CampaignModel(
            name="unaffected campaign",
            organization_id=s.org.id,
            workflow_id=s.campaign.workflow_id,
            created_by=s.campaign.created_by,
            source_type="csv",
            source_id="other",
            state="running",
            rate_limit_per_second=4,
        )
        run = WorkflowRunModel(
            name="failing campaign call",
            workflow_id=s.campaign.workflow_id,
            mode="ari",
            campaign_id=s.campaign.id,
        )
        api_run = WorkflowRunModel(
            name="api trigger", workflow_id=s.campaign.workflow_id, mode="ari"
        )
        session.add_all([other, run, api_run])
        await session.commit()
    details = {"provider": "deepgram", "service": "stt", "status_code": 402}
    try:
        # API-triggered runs and a caller outside the run's organization cannot
        # pause this campaign, even though they report the same provider error.
        assert (
            await db_client.pause_campaign_for_provider_error(
                s.org.id, api_run.id, **details
            )
            is None
        )
        assert (
            await db_client.pause_campaign_for_provider_error(
                s.org.id + 10000, run.id, **details
            )
            is None
        )
        async with asyncio.timeout(30):
            results = await asyncio.gather(
                *[
                    db_client.pause_campaign_for_provider_error(
                        s.org.id, run.id, **details
                    )
                    for _ in range(5)
                ]
            )
        assert results.count(s.campaign.id) == 1
        paused = await db_client.get_campaign(s.campaign.id, s.org.id)
        assert paused.state == "paused"
        assert len(paused.logs) == 1
        assert paused.logs[0]["details"] == {"workflow_run_id": run.id, **details}
        assert (await db_client.get_campaign(other.id, s.org.id)).state == "running"

        monkeypatch.setattr(
            runner.circuit_breaker, "reset", AsyncMock(return_value=True)
        )
        await runner.campaign_runner_service.resume_campaign(s.campaign.id, s.org.id)
        assert (
            await db_client.get_campaign(s.campaign.id, s.org.id)
        ).state == "running"
        assert (
            await db_client.pause_campaign_for_provider_error(
                s.org.id, run.id, **{**details, "status_code": 403}
            )
            == s.campaign.id
        )
        paused_again = await db_client.get_campaign(s.campaign.id, s.org.id)
        assert paused_again.state == "paused"
        assert [entry["details"]["status_code"] for entry in paused_again.logs] == [
            402,
            403,
        ]
    finally:
        async with sessions() as session:
            await session.execute(
                delete(WorkflowRunModel).where(WorkflowRunModel.id == api_run.id)
            )
            await session.execute(
                delete(CampaignModel).where(CampaignModel.id == other.id)
            )
            await session.commit()


@pytest.mark.asyncio
async def test_provider_error_during_resume_reset_is_not_lost(
    campaign_data, sessions, monkeypatch
):
    from api.services.campaign import runner

    s = campaign_data
    async with sessions() as session:
        run = WorkflowRunModel(
            name="error during resume",
            workflow_id=s.campaign.workflow_id,
            mode="ari",
            campaign_id=s.campaign.id,
        )
        session.add(run)
        await session.commit()
    details = {"provider": "deepgram", "service": "stt", "status_code": 402}
    await db_client.pause_campaign_for_provider_error(s.org.id, run.id, **details)
    resetting, release = asyncio.Event(), asyncio.Event()

    async def reset(*args):
        resetting.set()
        await release.wait()
        return True

    monkeypatch.setattr(runner.circuit_breaker, "reset", reset)
    resuming = asyncio.create_task(
        runner.campaign_runner_service.resume_campaign(s.campaign.id, s.org.id)
    )
    pausing = None
    try:
        await asyncio.wait_for(resetting.wait(), 3)
        pausing = asyncio.create_task(
            db_client.pause_campaign_for_provider_error(s.org.id, run.id, **details)
        )
        # The provider handler must wait for the reset's transaction, not skip
        # the currently paused row and let Resume overwrite the fresh error.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(pausing), 0.2)
        release.set()
        await asyncio.wait_for(resuming, 3)
        assert await asyncio.wait_for(pausing, 3) == s.campaign.id
        campaign = await db_client.get_campaign(s.campaign.id, s.org.id)
        assert campaign.state == "paused"
        assert len(campaign.logs) == 2
    finally:
        release.set()
        tasks = [resuming] + ([pausing] if pausing else [])
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)


@pytest.mark.asyncio
async def test_failed_resume_reset_leaves_campaign_paused(campaign_data, monkeypatch):
    from api.services.campaign import runner

    s = campaign_data
    await db_client.update_campaign(campaign_id=s.campaign.id, state="paused")
    monkeypatch.setattr(runner.circuit_breaker, "reset", AsyncMock(return_value=False))
    with pytest.raises(ValueError, match="Could not reset"):
        await runner.campaign_runner_service.resume_campaign(s.campaign.id, s.org.id)
    assert (await db_client.get_campaign(s.campaign.id, s.org.id)).state == "paused"


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes", [(5,), (5, 5), (3, 7), (2, 2, 2, 2, 2), (20, 20)])
async def test_parallel_claims_count_every_dispatch_once(
    sizes, dispatcher, campaign_data, sessions
):
    instance, seen = dispatcher
    results = await asyncio.gather(
        *[instance.process_batch(campaign_data.campaign.id, size) for size in sizes]
    )
    expected = min(10, sum(sizes))
    assert sum(results) == len(seen) == len(set(seen)) == expected
    async with sessions() as session:
        campaign = await session.get(CampaignModel, campaign_data.campaign.id)
        rows = list(
            (
                await session.execute(
                    select(QueuedRunModel).where(
                        QueuedRunModel.campaign_id == campaign.id
                    )
                )
            ).scalars()
        )
    assert campaign.processed_rows == expected
    assert sum(row.state == "processed" for row in rows) == expected
    assert all(row.state != "processing" for row in rows)


@pytest.mark.asyncio
async def test_progress_transition_is_idempotent_and_org_scoped(
    dispatcher, campaign_data, sessions
):
    instance, seen = dispatcher
    await instance.process_batch(campaign_data.campaign.id, 1)
    async with sessions() as session:
        row = await session.get(QueuedRunModel, seen[0])
        run_id = (
            await session.execute(
                select(WorkflowRunModel.id).where(
                    WorkflowRunModel.queued_run_id == row.id
                )
            )
        ).scalar_one()
    assert not await db_client.mark_campaign_run_dispatched(
        row.id, run_id, row.campaign_id, campaign_data.org.id + 1000000
    )
    assert not await db_client.mark_campaign_run_dispatched(
        row.id, run_id, row.campaign_id, campaign_data.org.id
    )
    async with sessions() as session:
        campaign = await session.get(CampaignModel, row.campaign_id)
    assert campaign.processed_rows == 1


@pytest.mark.asyncio
async def test_cancelled_batch_returns_real_claims(dispatcher, campaign_data, sessions):
    instance, _ = dispatcher
    started = asyncio.Event()

    async def wait_for_slot(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    instance.acquire_concurrent_slot.side_effect = wait_for_slot
    task = asyncio.create_task(instance.process_batch(campaign_data.campaign.id))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with sessions() as session:
        rows = list(
            (
                await session.execute(
                    select(QueuedRunModel).where(
                        QueuedRunModel.campaign_id == campaign_data.campaign.id
                    )
                )
            ).scalars()
        )
    assert all(row.state == "queued" for row in rows)


@pytest.mark.asyncio
async def test_paused_campaign_never_claims_work(dispatcher, campaign_data):
    instance, seen = dispatcher
    await db_client.update_campaign(campaign_data.campaign.id, state="paused")
    assert await instance.process_batch(campaign_data.campaign.id) == 0
    assert not seen


@pytest.mark.asyncio
async def test_shared_readiness_failure_precedes_claim(dispatcher, campaign_data):
    instance, seen = dispatcher
    instance.get_provider_for_campaign.side_effect = ValueError(
        "incomplete configuration"
    )
    with patch.object(
        db_client, "claim_queued_runs_for_processing", AsyncMock()
    ) as claim:
        with pytest.raises(ValueError):
            await instance.process_batch(campaign_data.campaign.id)
        claim.assert_not_awaited()
    assert not seen


@pytest.mark.asyncio
async def test_campaign_slot_keeps_org_and_campaign_limits():
    campaign = SimpleNamespace(id=48, orchestrator_metadata={"max_concurrency": 200})
    slot = CallConcurrencySlot(
        organization_id=206,
        slot_id="test",
        max_concurrent=250,
        source="campaign:48",
        scope_key="campaign:48",
    )
    with patch(
        "api.services.campaign.campaign_call_dispatcher.call_concurrency"
    ) as concurrency:
        concurrency.acquire_org_slot = AsyncMock(return_value=slot)
        assert (
            await CampaignCallDispatcher().acquire_concurrent_slot(206, campaign)
            == slot
        )
        assert (
            concurrency.acquire_org_slot.await_args.kwargs["scope_max_concurrent"]
            == 200
        )
        assert concurrency.acquire_org_slot.await_args.args == (206,)


@pytest.mark.asyncio
async def test_prior_undialed_workflow_does_not_strand_a_reclaimed_contact(
    campaign_data, sessions
):
    row = campaign_data.rows[0]
    async with sessions() as session:
        session.add(
            WorkflowRunModel(
                name="cancelled setup",
                workflow_id=campaign_data.campaign.workflow_id,
                campaign_id=campaign_data.campaign.id,
                queued_run_id=row.id,
                mode="ari",
                is_completed=True,
                logs={"campaign_dispatch": {"outcome": "not_started"}},
            )
        )
        await session.commit()
    await db_client.update_queued_run(row.id, state="processing")
    assert await db_client.return_processing_queued_runs_without_workflow([row.id]) == 1
    async with sessions() as session:
        requeued = await session.get(QueuedRunModel, row.id)
        assert requeued.state == "queued"


@pytest.fixture
async def finished_campaign(campaign_data, sessions):
    campaign = campaign_data.campaign
    async with sessions() as session:
        await session.execute(
            update(CampaignModel)
            .where(CampaignModel.id == campaign.id)
            .values(
                source_sync_status="completed",
                processed_rows=10,
                total_rows=10,
                last_activity_at=datetime.now(UTC),
            )
        )
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.campaign_id == campaign.id)
            .values(state="processed")
        )
        runs = [
            WorkflowRunModel(
                name="finished call",
                workflow_id=campaign.workflow_id,
                campaign_id=campaign.id,
                queued_run_id=row.id,
                mode="ari",
                state="completed",
                is_completed=True,
            )
            for row in campaign_data.rows
        ]
        session.add_all(runs)
        await session.commit()
    return SimpleNamespace(**vars(campaign_data), run=runs[0])


@pytest.mark.asyncio
async def test_campaign_completion_is_atomic_and_org_scoped(finished_campaign):
    s = finished_campaign
    assert (
        await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id + 1000000)
        is None
    )
    results = await asyncio.gather(
        *(
            db_client.complete_campaign_if_idle(s.campaign.id, s.org.id)
            for _ in range(3)
        )
    )
    completed = [campaign for campaign in results if campaign is not None]
    assert len(completed) == 1
    assert completed[0].state == "completed"
    assert completed[0].completed_at is not None


@pytest.mark.asyncio
async def test_completion_publishes_and_cleans_up_with_default_sessions(
    finished_campaign,
):
    from api.services.campaign.campaign_orchestrator import CampaignOrchestrator

    campaign = finished_campaign.campaign
    orchestrator = CampaignOrchestrator(AsyncMock())
    publish = AsyncMock()
    orchestrator.publisher.publish_campaign_completed = publish
    orchestrator._processing_locks[campaign.id] = datetime.now(UTC)

    # The application uses the default expire_on_commit=True. Fixture sessions
    # keep attributes loaded, which previously hid the detached-object error.
    with patch.object(db_client, "async_session", async_sessionmaker(db_client.engine)):
        await orchestrator._complete_campaign(campaign)
        await orchestrator._complete_campaign(campaign)

    publish.assert_awaited_once_with(
        campaign_id=campaign.id,
        total_rows=10,
        processed_rows=10,
        failed_rows=0,
        duration_seconds=None,
    )
    assert campaign.id not in orchestrator._processing_locks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,completed",
    [
        ("initialized", False),
        ("running", False),
        ("completed", False),
        ("initialized", True),
        ("running", True),
    ],
)
async def test_campaign_waits_for_all_calls(
    finished_campaign, sessions, state, completed
):
    s = finished_campaign
    async with sessions() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == s.run.id)
            .values(state=state, is_completed=completed)
        )
        await session.commit()
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,delay,blocks,dispatchable",
    [
        ("queued", None, True, True),
        ("queued", 120, True, False),
        ("queued", -1, True, True),
        ("processing", None, True, False),
        ("failed", None, False, False),
        ("processed", None, False, False),
    ],
)
async def test_campaign_counts_future_retries_and_processing_rows(
    finished_campaign, sessions, state, delay, blocks, dispatchable
):
    s = finished_campaign
    scheduled = (
        datetime.now(UTC) + timedelta(seconds=delay) if delay is not None else None
    )
    async with sessions() as session:
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.id == s.rows[0].id)
            .values(state=state, scheduled_for=scheduled)
        )
        await session.commit()
    assert (
        await db_client.has_dispatchable_campaign_runs(s.campaign.id, s.org.id)
        is dispatchable
    )
    assert not await db_client.has_dispatchable_campaign_runs(
        s.campaign.id, s.org.id + 1000000
    )
    result = await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id)
    assert (result is None) is blocks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,sync_status",
    [
        ("running", "pending"),
        ("running", "in_progress"),
        ("running", "failed"),
        ("syncing", "completed"),
        ("paused", "completed"),
        ("failed", "completed"),
    ],
)
async def test_only_running_fully_synced_campaigns_complete(
    finished_campaign, sessions, state, sync_status
):
    s = finished_campaign
    await db_client.update_campaign(
        s.campaign.id, state=state, source_sync_status=sync_status
    )
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None


@pytest.mark.asyncio
async def test_empty_synced_campaign_completes(finished_campaign, sessions):
    s = finished_campaign
    async with sessions() as session:
        await session.execute(
            delete(WorkflowRunModel).where(
                WorkflowRunModel.campaign_id == s.campaign.id
            )
        )
        await session.execute(
            delete(QueuedRunModel).where(QueuedRunModel.campaign_id == s.campaign.id)
        )
        await session.commit()
    assert (
        await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is not None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("exhausted", [False, True])
async def test_duplicate_retry_decisions_are_atomic_and_block_completion(
    finished_campaign, sessions, exhausted
):
    s = finished_campaign
    await db_client.update_campaign(
        s.campaign.id,
        retry_config={
            "enabled": True,
            "max_retries": 1,
            "retry_delay_seconds": 120,
        },
    )
    await db_client.update_workflow_run(
        s.run.id, state="initialized", is_completed=False
    )
    if exhausted:
        await db_client.update_queued_run(s.rows[0].id, retry_count=1)
    await asyncio.gather(
        *(
            schedule_campaign_retry(s.run, "busy", organization_id=s.org.id)
            for _ in range(3)
        )
    )
    async with sessions() as session:
        retries = list(
            (
                await session.scalars(
                    select(QueuedRunModel).where(
                        QueuedRunModel.parent_queued_run_id == s.rows[0].id
                    )
                )
            ).all()
        )
        run = await session.get(WorkflowRunModel, s.run.id)
        campaign = await session.get(CampaignModel, s.campaign.id)
    assert len(retries) == (0 if exhausted else 1)
    assert campaign.failed_rows == (1 if exhausted else 0)
    assert run.logs["campaign_retry_decision"]["outcome"] == (
        "exhausted" if exhausted else "scheduled"
    )
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None

    await db_client.update_workflow_run(s.run.id, state="completed", is_completed=True)
    result = await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id)
    assert (result is not None) is exhausted
    if not exhausted:
        assert retries[0].scheduled_for > datetime.now(UTC)
        assert retries[0].context_variables["retry_attempt"] == 1
        assert not await db_client.has_dispatchable_campaign_runs(
            s.campaign.id, s.org.id
        )
        await db_client.update_queued_run(retries[0].id, state="failed")
        assert (
            await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id)
            is not None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config,reason",
    [
        ({"enabled": False}, "busy"),
        ({"retry_on_busy": False}, "busy"),
        ({"retry_on_no_answer": False}, "no_answer"),
        ({"retry_on_voicemail": False}, "voicemail"),
    ],
)
async def test_disabled_retries_do_not_block_completion(
    finished_campaign, config, reason
):
    s = finished_campaign
    await db_client.update_campaign(s.campaign.id, retry_config=config)
    await schedule_campaign_retry(s.run, reason, organization_id=s.org.id)
    assert await db_client.get_queued_runs_count(s.campaign.id, ["queued"]) == 0
    assert (
        await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is not None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_dropped_voicemail_schedules_one_retry_before_run_ends(
    finished_campaign, sessions, legacy
):
    from api.enums import AnswerAction
    from api.schemas.answer_supervisor import AnswerSupervisorConfig
    from api.services.pipecat.answer_classification import MachineSubtype
    from api.services.pipecat.processors.answer_supervisor import AnswerVerdict
    from api.services.workflow.answer_handling import handle_answer
    from api.services.workflow.pipecat_engine import PipecatEngine

    s = finished_campaign
    await db_client.update_campaign(
        s.campaign.id,
        retry_config={
            "enabled": True,
            "max_retries": 1,
            "retry_delay_seconds": 120,
            "retry_on_voicemail": True,
        },
    )
    if legacy:
        async with sessions() as session:
            await session.execute(
                update(WorkflowModel)
                .where(WorkflowModel.id == s.run.workflow_id)
                .values(organization_id=None)
            )
            await session.commit()
    # The verdict lands while the call is still live.
    await db_client.update_workflow_run(s.run.id, state="running", is_completed=False)
    engine = PipecatEngine(
        workflow=None, call_context_vars={}, workflow_run_id=s.run.id
    )
    engine.end_call_with_reason = AsyncMock()
    supervisor = SimpleNamespace(
        config=AnswerSupervisorConfig(),
        wait_for_verdict=AsyncMock(
            return_value=AnswerVerdict(
                AnswerAction.DROP, "voicemail", MachineSubtype.VOICEMAIL
            )
        ),
        commit=lambda verdict: True,
        wait_closed=AsyncMock(side_effect=asyncio.Event().wait),
    )

    async def retries():
        async with sessions() as session:
            rows = await session.scalars(
                select(QueuedRunModel).where(
                    QueuedRunModel.parent_queued_run_id == s.rows[0].id
                )
            )
            return [(r.retry_reason, r.retry_count) for r in rows]

    await asyncio.wait_for(handle_answer(engine, supervisor), 5)
    assert await retries() == [("voicemail", 1)]
    engine.end_call_with_reason.assert_awaited_once_with(
        "voicemail_detected", abort_immediately=True
    )
    # Another path deciding for the same run must not add a second retry.
    await schedule_campaign_retry(s.run, "voicemail", organization_id=s.org.id)
    assert await retries() == [("voicemail", 1)]
    # The carrier's completed callback can make the run terminal at any point
    # after hangup; the queued retry keeps the campaign open.
    await db_client.update_workflow_run(s.run.id, state="completed", is_completed=True)
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None


@pytest.mark.asyncio
async def test_retry_decision_cannot_cross_organizations(finished_campaign):
    s = finished_campaign
    result = await db_client.record_campaign_retry_decision(
        s.run.id, s.campaign.id, s.org.id + 1000000, "busy", datetime.now(UTC)
    )
    assert result is None
    assert await db_client.get_queued_runs_count(s.campaign.id, ["queued"]) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_batch_flag", [False, True])
async def test_crashed_worker_claims_are_redispatched_then_campaign_completes(
    campaign_data, dispatcher, sessions, stale_batch_flag
):
    from api.services.campaign import campaign_orchestrator
    from api.services.campaign.campaign_event_protocol import BatchCompletedEvent

    s = campaign_data
    instance, seen = dispatcher
    await db_client.update_campaign(s.campaign.id, source_sync_status="completed")
    claimed = await db_client.claim_queued_runs_for_processing(
        s.campaign.id, datetime.now(UTC), limit=10
    )
    assert len(claimed) == 10
    # A killed worker cannot run the dispatcher's finally block.
    async with sessions() as session:
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.campaign_id == s.campaign.id)
            .values(claimed_at=expired_claim_time())
        )
        await session.commit()
    assert not await db_client.has_dispatchable_campaign_runs(s.campaign.id, s.org.id)
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None

    orchestrator = campaign_orchestrator.CampaignOrchestrator(AsyncMock())
    orchestrator.publisher.publish_campaign_completed = AsyncMock()
    if stale_batch_flag:
        orchestrator._batch_in_progress[s.campaign.id] = expired_claim_time()
    with (
        patch.object(
            db_client, "get_campaigns_by_status", AsyncMock(return_value=[s.campaign])
        ),
        patch.object(campaign_orchestrator, "enqueue_job", AsyncMock()) as enqueue,
        patch.object(
            campaign_orchestrator.circuit_breaker,
            "is_circuit_open",
            AsyncMock(return_value=(False, None)),
        ),
    ):
        await orchestrator._check_stale_campaigns()
        enqueue.assert_awaited_once()
        orchestrator.publisher.publish_campaign_completed.assert_not_awaited()
        assert await instance.process_batch(s.campaign.id, 10) == 10
        assert len(seen) == len(set(seen)) == 10
        async with sessions() as session:
            await session.execute(
                update(WorkflowRunModel)
                .where(WorkflowRunModel.campaign_id == s.campaign.id)
                .values(state="completed", is_completed=True)
            )
            await session.commit()
        await orchestrator._handle_event(BatchCompletedEvent(campaign_id=s.campaign.id))
        orchestrator.publisher.publish_campaign_completed.assert_awaited_once()
    campaign = await db_client.get_campaign_by_id(s.campaign.id)
    assert campaign.state == "completed"
    assert campaign.processed_rows == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", [False, True])
async def test_fresh_claim_lease_ignores_source_age_and_resets_on_reclaim(
    campaign_data, sessions, scheduled
):
    s = campaign_data
    old = datetime.now(UTC) - timedelta(days=1)
    async with sessions() as session:
        await session.execute(
            update(QueuedRunModel)
            .where(QueuedRunModel.campaign_id == s.campaign.id)
            .values(
                created_at=old, claimed_at=old, scheduled_for=old if scheduled else None
            )
        )
        await session.commit()
    before_claim = datetime.now(UTC)
    claimed = await db_client.claim_queued_runs_for_processing(
        s.campaign.id, before_claim, limit=10
    )
    assert len(claimed) == 10
    assert all(row.claimed_at >= before_claim for row in claimed)
    assert (
        await db_client.recover_stale_campaign_claims(
            s.campaign.id, s.org.id, claimed_before=expired_claim_time()
        )
        == 0
    )
    assert (
        await db_client.return_processing_queued_runs_without_workflow([claimed[0].id])
        == 1
    )
    before_reclaim = datetime.now(UTC)
    reclaimed = await db_client.claim_queued_runs_for_processing(
        s.campaign.id, before_reclaim, limit=10
    )
    assert len(reclaimed) == 1
    assert reclaimed[0].id == claimed[0].id
    assert reclaimed[0].claimed_at >= before_reclaim


@pytest.mark.asyncio
async def test_legacy_processing_claim_gets_a_full_lease_before_recovery(
    campaign_data, sessions
):
    s = campaign_data
    row = s.rows[0]
    await db_client.update_queued_run(
        row.id, state="processing", created_at=expired_claim_time(), claimed_at=None
    )
    before_scan = datetime.now(UTC)
    assert (
        await db_client.recover_stale_campaign_claims(
            s.campaign.id, s.org.id, claimed_before=expired_claim_time()
        )
        == 0
    )
    async with sessions() as session:
        leased = await session.get(QueuedRunModel, row.id)
    assert leased.state == "processing"
    assert leased.claimed_at >= before_scan
    # Repeated scans must not extend the legacy lease indefinitely.
    assert (
        await db_client.recover_stale_campaign_claims(
            s.campaign.id, s.org.id, claimed_before=expired_claim_time()
        )
        == 0
    )
    async with sessions() as session:
        unchanged = await session.get(QueuedRunModel, row.id)
    assert unchanged.claimed_at == leased.claimed_at
    assert (
        await db_client.recover_stale_campaign_claims(
            s.campaign.id, s.org.id, claimed_before=leased.claimed_at
        )
        == 1
    )
    async with sessions() as session:
        recovered = await session.get(QueuedRunModel, row.id)
    assert recovered.state == "queued"
    assert recovered.claimed_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("active_call", [False, True])
async def test_expired_dispatch_bookkeeping_is_recovered_once_without_redial(
    finished_campaign, sessions, active_call
):
    s = finished_campaign
    await db_client.update_campaign(s.campaign.id, processed_rows=9)
    await db_client.update_queued_run(
        s.rows[0].id,
        state="processing",
        claimed_at=expired_claim_time(),
        processed_at=None,
    )
    if active_call:
        await db_client.update_workflow_run(
            s.run.id,
            state="initialized",
            is_completed=False,
            gathered_context={"call_initiation_uncertain": True},
        )
    recovered = await asyncio.wait_for(
        asyncio.gather(
            *(
                db_client.recover_stale_campaign_claims(
                    s.campaign.id, s.org.id, claimed_before=expired_claim_time()
                )
                for _ in range(3)
            )
        ),
        timeout=5,
    )
    assert sum(recovered) == 1
    assert not await db_client.mark_campaign_run_dispatched(
        s.rows[0].id, s.run.id, s.campaign.id, s.org.id
    )
    async with sessions() as session:
        row = await session.get(QueuedRunModel, s.rows[0].id)
        campaign = await session.get(CampaignModel, s.campaign.id)
    assert row.state == "processed"
    assert row.processed_at is not None
    assert row.claimed_at is None
    assert campaign.processed_rows == 10
    assert not await db_client.has_dispatchable_campaign_runs(s.campaign.id, s.org.id)
    if active_call:
        assert (
            await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None
        )
        await db_client.update_workflow_run(
            s.run.id, state="completed", is_completed=True
        )
    assert (
        await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is not None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("also_dialed", [False, True])
async def test_stale_claim_only_requeues_when_entire_workflow_history_never_dialed(
    finished_campaign, sessions, also_dialed
):
    s = finished_campaign
    await db_client.update_campaign(s.campaign.id, processed_rows=9)
    await db_client.update_queued_run(
        s.rows[0].id, state="processing", claimed_at=expired_claim_time()
    )
    await db_client.update_workflow_run(
        s.run.id, logs={"campaign_dispatch": {"outcome": "not_started"}}
    )
    if also_dialed:
        async with sessions() as session:
            session.add(
                WorkflowRunModel(
                    name="later dial attempt",
                    workflow_id=s.campaign.workflow_id,
                    campaign_id=s.campaign.id,
                    queued_run_id=s.rows[0].id,
                    mode="ari",
                    state="completed",
                    is_completed=True,
                )
            )
            await session.commit()
    assert (
        await db_client.recover_stale_campaign_claims(
            s.campaign.id, s.org.id, claimed_before=expired_claim_time()
        )
        == 1
    )
    async with sessions() as session:
        row = await session.get(QueuedRunModel, s.rows[0].id)
        campaign = await session.get(CampaignModel, s.campaign.id)
    assert row.state == ("processed" if also_dialed else "queued")
    assert campaign.processed_rows == (10 if also_dialed else 9)
    if not also_dialed:
        assert row.processed_at is None
        assert (
            await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("inactive_campaign", [False, True])
async def test_claim_recovery_requires_running_campaign_and_matching_org(
    campaign_data, sessions, inactive_campaign
):
    s = campaign_data
    await db_client.update_queued_run(
        s.rows[0].id, state="processing", claimed_at=expired_claim_time()
    )
    await db_client.update_queued_run(s.rows[1].id, state="processing", claimed_at=None)
    if inactive_campaign:
        await db_client.update_campaign(s.campaign.id, state="paused")
    assert (
        await db_client.recover_stale_campaign_claims(
            s.campaign.id,
            s.org.id if inactive_campaign else s.org.id + 1000000,
            claimed_before=expired_claim_time(),
        )
        == 0
    )
    async with sessions() as session:
        expired = await session.get(QueuedRunModel, s.rows[0].id)
        legacy = await session.get(QueuedRunModel, s.rows[1].id)
    assert expired.state == legacy.state == "processing"
    assert legacy.claimed_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state, status, expected",
    [
        ("running", "completed", "error"),
        ("running", "busy", "busy"),
        ("initialized", "no-answer", "no-answer"),
        ("initialized", "completed", "agent_not_started"),
    ],
)
async def test_hangup_arms_recovery_for_a_lost_campaign_worker(
    campaign_data,
    sessions,
    monkeypatch,
    no_disposition_mapping,
    state,
    status,
    expected,
):
    from api.services.telephony import status_processor
    from api.tasks import arq, voice_recovery

    campaign = campaign_data.campaign
    async with sessions() as session:
        run = WorkflowRunModel(
            name="campaign media",
            workflow_id=campaign.workflow_id,
            mode="twilio",
            campaign_id=campaign.id,
            queued_run_id=campaign_data.rows[0].id,
            state=state,
            gathered_context={"call_id": "carrier"},
        )
        session.add(run)
        await session.commit()
    assert run.voice_recovery_at is None

    notify = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(
        status_processor.campaign_call_dispatcher, "release_call_slot", AsyncMock()
    )
    monkeypatch.setattr(status_processor, "notify_campaign_call_completed", AsyncMock())
    monkeypatch.setattr(voice_recovery, "notify_campaign_call_completed", notify)
    monkeypatch.setattr(
        voice_recovery.rate_limiter, "has_workflow_slot", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(arq, "enqueue_job", enqueue)
    callback = status_processor.StatusCallbackRequest(
        call_id="carrier", status=status, duration="3"
    )

    async def deliver():
        if state == "initialized":
            # Crash immediately after the verified terminal record commits.
            with patch.object(
                status_processor.campaign_call_dispatcher,
                "release_call_slot",
                side_effect=RuntimeError("worker stopped"),
            ):
                with pytest.raises(RuntimeError, match="worker stopped"):
                    await status_processor._process_status_update(run.id, callback)
        else:
            await status_processor._process_status_update(run.id, callback)

    await deliver()
    async with sessions() as session:
        current = await session.get(WorkflowRunModel, run.id)
        assert not current.is_completed and current.voice_recovery_at > datetime.now(
            UTC
        )
        deadline = datetime.now(UTC) - timedelta(minutes=5)
        current.voice_recovery_at = deadline
        await session.commit()

    # A redelivery must not postpone recovery. Only the winner fires the webhook.
    await deliver()
    row = (run.id, campaign.organization_id, deadline)
    assert row in await db_client.due_voice_runs()
    await voice_recovery._recover(*row)
    await voice_recovery._recover(*row)
    notify.assert_awaited_once_with(campaign.id, run.id)
    enqueue.assert_awaited_once()
    async with sessions() as session:
        current = await session.get(WorkflowRunModel, run.id)
        retries = list(
            await session.scalars(
                select(QueuedRunModel).where(
                    QueuedRunModel.parent_queued_run_id == run.queued_run_id
                )
            )
        )
        if status in {"busy", "no-answer"}:
            assert len(retries) == 1
            assert retries[0].retry_reason == status.replace("-", "_")
            assert (
                current.logs["campaign_retry_decision"]["retry_run_id"] == retries[0].id
            )
        else:
            assert not retries
        assert current.gathered_context["call_disposition"] == expected
        assert current.gathered_context["mapped_call_disposition"] == expected
        assert current.usage_info["call_duration_seconds"] == 3
        if expected != "error":
            assert current.gathered_context["call_status"] == status
            assert "error" not in current.gathered_context
        assert (
            current.is_completed
            and current.extra["workflow_completion"]["integrations_only"]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["media", "slot", "abort"])
async def test_lost_recovery_cannot_publish_a_campaign_retry(
    campaign_data, sessions, monkeypatch, no_disposition_mapping, race
):
    from api.tasks import arq, voice_recovery

    campaign = campaign_data.campaign
    deadline = datetime.now(UTC) - timedelta(minutes=5)
    async with sessions() as session:
        run = WorkflowRunModel(
            name="interrupted campaign",
            workflow_id=campaign.workflow_id,
            mode="twilio",
            campaign_id=campaign.id,
            queued_run_id=campaign_data.rows[0].id,
            state="initialized",
            gathered_context={"call_id": "carrier"},
            logs={
                "provider_terminated": True,
                "terminal_call": {"status": "busy", "call_id": "carrier"},
            },
            voice_recovery_at=deadline,
        )
        session.add(run)
        await session.commit()
    enqueue = AsyncMock()
    monkeypatch.setattr(arq, "enqueue_job", enqueue)
    monkeypatch.setattr(
        voice_recovery.rate_limiter,
        "has_workflow_slot",
        AsyncMock(side_effect=[False, race == "slot"]),
    )
    plan_retry = voice_recovery.plan_campaign_retry

    async def plan(*args, **kwargs):
        decision = await plan_retry(*args, **kwargs)
        assert decision is not None
        if race == "media":
            assert await db_client.mark_workflow_run_running(
                run.id, campaign.organization_id
            )
        return decision

    monkeypatch.setattr(voice_recovery, "plan_campaign_retry", plan)
    if race == "abort":
        persist = db_client.record_campaign_retry_decision

        async def interrupt(**kwargs):
            assert await persist(**kwargs)
            raise RuntimeError("abort after inserting retry")

        monkeypatch.setattr(db_client, "record_campaign_retry_decision", interrupt)
    assert not await voice_recovery._recover(run.id, campaign.organization_id, deadline)
    enqueue.assert_not_awaited()
    async with sessions() as session:
        current = await session.get(WorkflowRunModel, run.id)
        assert not current.is_completed
        assert "campaign_retry_decision" not in current.logs
        assert (
            await session.scalar(
                select(QueuedRunModel.id).where(
                    QueuedRunModel.parent_queued_run_id == run.queued_run_id
                )
            )
            is None
        )
