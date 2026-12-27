"""Schedule and cursor contracts for periodic enqueue work."""

import asyncio
import importlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text, update
from sqlalchemy.exc import IntegrityError

from api.db.models import (
    OrganizationModel,
    WebhookDeliveryModel,
    WorkflowDefinitionModel,
    WorkflowModel,
    WorkflowRunModel,
    WorkflowRunTextSessionModel,
)
from api.tasks import arq, text_chat_inactivity, webhook_delivery


def test_share_logo_cleanup_runs_daily():
    jobs = {job.name: job for job in arq.WorkerSettings.cron_jobs}
    sweep = jobs["cron:sweep_share_logos"]
    assert (sweep.hour, sweep.minute) == (3, 40)


def test_one_five_minute_cron_schedules_both_queues_on_startup():
    jobs = {job.name: job for job in arq.WorkerSettings.cron_jobs}
    sweep = jobs["cron:sweep_due_jobs"]
    assert sweep.run_at_startup and sweep.minute == set(range(0, 60, 5))
    assert sweep.second == 30
    assert "cron:sweep_inactive_text_chat_sessions" not in jobs
    assert "cron:sweep_webhook_deliveries" not in jobs
    assert jobs["cron:sweep_abandoned_voice_runs"].timeout_s == 150
    assert jobs["cron:sweep_workflow_completions"].minute == set(range(0, 60, 15))


@pytest.mark.parametrize(
    "failed", ["sweep_webhook_deliveries", "sweep_inactive_text_chat_sessions"]
)
async def test_other_queue_finishes_before_reporting_a_failed_sweep(
    monkeypatch, failed
):
    finished = []

    async def healthy(ctx):
        await asyncio.sleep(0)
        finished.append(ctx)

    async def broken(ctx):
        raise RuntimeError("lost connection")

    for name in ("sweep_webhook_deliveries", "sweep_inactive_text_chat_sessions"):
        monkeypatch.setattr(arq, name, broken if name == failed else healthy)
    with pytest.raises(ExceptionGroup) as error:
        await arq.sweep_due_jobs({"worker": 1})
    assert len(error.value.exceptions) == 1
    assert isinstance(error.value.exceptions[0], RuntimeError)
    assert finished == [{"worker": 1}]


async def _workflow(session):
    org = OrganizationModel(provider_id="cron-test-org")
    session.add(org)
    await session.flush()
    workflow = WorkflowModel(
        name="Sweep test",
        organization_id=org.id,
        workflow_configurations={"text_chat_inactivity_timeout_seconds": 900},
    )
    session.add(workflow)
    await session.flush()
    return workflow


async def test_webhook_cursor_keeps_ties_and_the_original_cutoff(
    async_session, db_session, monkeypatch
):
    workflow = await _workflow(async_session)
    run = WorkflowRunModel(
        name="Done", workflow_id=workflow.id, mode="twilio", is_completed=True
    )
    async_session.add(run)
    await async_session.flush()
    now = datetime.now(UTC)
    due = now - timedelta(hours=1)
    earlier = due - timedelta(minutes=1)

    def delivery(i, when, status="pending"):
        return WebhookDeliveryModel(
            organization_id=workflow.organization_id,
            workflow_run_id=run.id,
            webhook_node_id=str(i),
            endpoint_url="https://example.test",
            payload={"unused": "large"},
            attempt_count=2,
            status=status,
            scheduled_for=when,
        )

    tied = [delivery(i, due) for i in range(102)]
    oldest = delivery("first", earlier)
    rows = [
        *tied,
        oldest,
        delivery("later", now + timedelta(hours=1)),
        delivery("done", due, "succeeded"),
    ]
    async_session.add_all(rows)
    await async_session.flush()
    first_page = await db_session.get_due_webhook_deliveries(now=now, limit=2)
    assert [r.id for r in first_page] == [oldest.id, tied[0].id]
    assert set(first_page[0]._mapping) == {"id", "attempt_count", "scheduled_for"}
    fetch = AsyncMock(wraps=db_session.get_due_webhook_deliveries)
    enqueue = AsyncMock()
    monkeypatch.setattr(db_session, "get_due_webhook_deliveries", fetch)
    monkeypatch.setattr(webhook_delivery, "_enqueue_delivery", enqueue)
    await webhook_delivery.sweep_webhook_deliveries({})
    assert fetch.await_count == 2
    first, second = (call.kwargs for call in fetch.await_args_list)
    assert first["now"] == second["now"]
    assert first["after"] is None and second["after"] == (due, tied[98].id)
    assert [call.args[0] for call in enqueue.await_args_list] == [
        oldest.id,
        *(r.id for r in tied),
    ]
    enqueue.assert_any_await(
        oldest.id, attempt_count=2, reclaim_token=int(earlier.timestamp())
    )


async def test_chat_candidates_keep_timeout_and_timestamp_fallbacks_without_transcripts(
    async_session, db_session
):
    workflow = await _workflow(async_session)
    definition = WorkflowDefinitionModel(
        workflow_id=workflow.id,
        workflow_configurations={"text_chat_inactivity_timeout_seconds": 300},
    )
    async_session.add(definition)
    await async_session.flush()
    activity = datetime.now(UTC) - timedelta(hours=1)
    ids = []
    for definition_id in (definition.id, None):
        run = WorkflowRunModel(
            name="Chat",
            workflow_id=workflow.id,
            definition_id=definition_id,
            mode="textchat",
            is_completed=False,
            created_at=activity,
        )
        async_session.add(run)
        await async_session.flush()
        ids.append(run.id)
        async_session.add(
            WorkflowRunTextSessionModel(
                workflow_run_id=run.id, revision=7, created_at=activity
            )
        )
    await async_session.flush()
    session = WorkflowRunTextSessionModel
    await async_session.execute(
        update(session).where(session.workflow_run_id == ids[0]).values(updated_at=None)
    )
    await async_session.execute(
        update(session)
        .where(session.workflow_run_id == ids[1])
        .values(updated_at=None, created_at=None)
    )
    async_session.expunge_all()
    cursor = 0
    for run_id, timeout in zip(ids, [300, 900], strict=True):
        [row] = await db_session.get_inactive_workflow_run_text_sessions(
            active_since=activity,
            inactive_before=activity,
            after_run_id=cursor,
            limit=1,
        )
        assert row.workflow_run_id == run_id and row.revision == 7
        assert {"checkpoint", "session_data"} <= inspect(row).unloaded
        assert "logs" in inspect(row.workflow_run).unloaded
        assert (
            text_chat_inactivity._text_chat_inactivity_timeout_seconds(row) == timeout
        )
        assert text_chat_inactivity._text_chat_inactivity_deadline(
            row, inactivity_timeout_seconds=timeout
        ) == activity + timedelta(seconds=timeout)
        cursor = run_id


async def test_sweep_indexes_recover_interrupted_builds_and_roll_back(test_engine):
    migration = importlib.import_module(
        "api.alembic.versions.c143b2e4a81f_index_periodic_sweeps"
    )
    schema = f"sweep_indexes_{uuid4().hex}"

    def migrate(connection, step):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            step()

    async with test_engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        try:
            await conn.execute(text(f'SET search_path TO "{schema}"'))
            for ddl in (
                "CREATE TABLE workflow_runs (id int, mode text, is_completed boolean)",
                "CREATE TABLE webhook_deliveries (id int, scheduled_for timestamptz, status text)",
                "CREATE TABLE telephony_phone_numbers (telephony_configuration_id int, organization_id int, extra_metadata json)",
                "CREATE INDEX idx_webhook_deliveries_pending_scheduled ON webhook_deliveries (scheduled_for) WHERE status = 'pending'",
                "INSERT INTO workflow_runs VALUES (1,'textchat',false),(2,'textchat',false)",
                r"""INSERT INTO telephony_phone_numbers VALUES (1,1,'{"legacy":"\u0000"}')""",
            ):
                await conn.execute(text(ddl))
            # Interrupt a concurrent build after the invalid index is visible.
            with pytest.raises(IntegrityError):
                await conn.execute(
                    text(
                        "CREATE UNIQUE INDEX CONCURRENTLY idx_workflow_runs_incomplete_text "
                        "ON workflow_runs (is_completed)"
                    )
                )
            valid_names = text(
                "SELECT c.relname FROM pg_index i JOIN pg_class c ON i.indexrelid = c.oid "
                "WHERE c.relnamespace = current_schema()::regnamespace AND i.indisvalid"
            )
            for _ in range(2):
                await conn.commit()
                await conn.run_sync(migrate, migration.upgrade)
                assert set(await conn.scalars(valid_names)) == {
                    "idx_workflow_runs_incomplete_text",
                    "idx_phone_numbers_open_rentals",
                    "idx_webhook_deliveries_pending_due",
                }
            await conn.commit()
            await conn.run_sync(migrate, migration.downgrade)
            assert set(await conn.scalars(valid_names)) == {
                "idx_webhook_deliveries_pending_scheduled",
            }
        finally:
            await conn.execute(text("RESET search_path"))
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
