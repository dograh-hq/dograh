"""A batch that fails must not end the campaign, and must not dial anyone twice."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from api.db import db_client
from api.db.models import QueuedRunModel, WorkflowRunModel
from api.services.campaign import campaign_orchestrator
from api.services.campaign.campaign_call_dispatcher import BatchResult
from api.services.campaign.campaign_event_protocol import (
    BatchCompletedEvent,
    BatchFailedEvent,
    CallCompletedEvent,
)
from api.tasks import campaign_tasks
from api.tests.test_campaign_call_dispatcher import (
    campaign_data as campaign_data,
)
from api.tests.test_campaign_call_dispatcher import (
    dispatcher as dispatcher,
)
from api.tests.test_campaign_call_dispatcher import (
    sessions as sessions,
)
from api.tests.test_campaign_completion import completion as completion

FAILURE_KEY = "consecutive_batch_failures"
MAX_FAILURES = 5


class Outage(Exception):
    """Stands in for a short database or Redis fault."""


async def eventually(condition, timeout=2):
    """Let background retries run until the condition holds."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    return condition()


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(
        campaign_orchestrator.CampaignOrchestrator,
        "BATCH_RETRY_BASE_DELAY_SECONDS",
        0,
        raising=False,
    )


@pytest.fixture
def task(monkeypatch):
    """The batch job with every collaborator replaced."""
    db = SimpleNamespace(
        update_campaign=AsyncMock(),
        append_campaign_log=AsyncMock(),
        reset_campaign_metadata_counter=AsyncMock(),
    )
    publisher = SimpleNamespace(
        publish_batch_completed=AsyncMock(), publish_batch_failed=AsyncMock()
    )
    process = AsyncMock(return_value=BatchResult(processed=3))
    get_publisher = AsyncMock(return_value=publisher)
    monkeypatch.setattr(campaign_tasks, "db_client", db)
    monkeypatch.setattr(campaign_tasks, "get_campaign_event_publisher", get_publisher)
    monkeypatch.setattr(
        campaign_tasks,
        "campaign_call_dispatcher",
        SimpleNamespace(process_batch_result=process),
    )
    return SimpleNamespace(
        db=db, publisher=publisher, process=process, get_publisher=get_publisher
    )


@pytest.fixture
def failing(completion, no_wait):
    """The orchestrator with one running batch and an in-memory failure count."""
    s = completion
    s.db.has_dispatchable_campaign_runs.return_value = True
    s.db.complete_campaign_if_idle.return_value = None
    s.enqueue.side_effect = [
        SimpleNamespace(job_id=f"job-{number}") for number in range(1, 50)
    ]

    async def record(campaign_id, organization_id, *, error, max_consecutive):
        if s.campaign.state != "running":
            return None
        count = s.campaign.orchestrator_metadata.get(FAILURE_KEY, 0) + 1
        s.campaign.orchestrator_metadata = {FAILURE_KEY: count}
        if count >= max_consecutive:
            s.campaign.state = "paused"
            s.campaign.orchestrator_metadata = {}
        return count

    async def reset(campaign_id, key):
        s.campaign.orchestrator_metadata = {}

    s.db.record_campaign_batch_failure = AsyncMock(side_effect=record)
    s.db.reset_campaign_metadata_counter = AsyncMock(side_effect=reset)
    return s


def failed(batch_id=None):
    return BatchFailedEvent(
        campaign_id=48,
        error="connection lost",
        metadata={"batch_id": batch_id} if batch_id else {},
    )


# --- the batch job ---------------------------------------------------------


@pytest.mark.asyncio
async def test_transient_error_leaves_campaign_running(task):
    task.process.side_effect = Outage("connection lost")

    with pytest.raises(Outage):
        await campaign_tasks.process_campaign_batch({"job_id": "job-1"}, 48)

    task.db.update_campaign.assert_not_called()
    task.publisher.publish_batch_failed.assert_awaited_once()
    sent = task.publisher.publish_batch_failed.await_args.kwargs
    assert sent["campaign_id"] == 48
    assert sent["error"] == "connection lost"
    assert sent["metadata"] == {"batch_id": "job-1"}


@pytest.mark.asyncio
async def test_permanent_error_fails_campaign_before_reporting(task):
    task.process.side_effect = ValueError("Telephony configuration not found")
    order = []
    task.db.update_campaign.side_effect = lambda **_: order.append("state")
    task.publisher.publish_batch_failed.side_effect = lambda **_: order.append("event")

    with pytest.raises(ValueError, match="Telephony configuration"):
        await campaign_tasks.process_campaign_batch({}, 48)

    task.db.update_campaign.assert_awaited_once_with(campaign_id=48, state="failed")
    assert task.db.append_campaign_log.await_args.kwargs["event"] == "batch_failed"
    # An orchestrator that reads the campaign on this event must see "failed".
    assert order == ["state", "event"]


@pytest.mark.asyncio
async def test_permanent_error_is_reported_when_state_cannot_be_saved(task):
    task.process.side_effect = ValueError("Telephony configuration not found")
    task.db.update_campaign.side_effect = Outage("database down")

    with pytest.raises(ValueError, match="Telephony configuration"):
        await campaign_tasks.process_campaign_batch({}, 48)

    task.publisher.publish_batch_failed.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["connect", "publish"])
async def test_error_reporting_a_finished_batch_is_not_a_batch_failure(task, fails):
    if fails == "connect":
        task.get_publisher.side_effect = Outage("redis down")
    else:
        task.publisher.publish_batch_completed.side_effect = Outage("redis down")

    with pytest.raises(Outage, match="redis down"):
        await campaign_tasks.process_campaign_batch({}, 48)

    task.db.update_campaign.assert_not_called()
    task.publisher.publish_batch_failed.assert_not_called()


@pytest.mark.asyncio
async def test_finished_batch_is_reported_when_the_count_cannot_be_reset(task):
    task.db.reset_campaign_metadata_counter.side_effect = Outage("database down")

    await campaign_tasks.process_campaign_batch({}, 48)

    task.db.reset_campaign_metadata_counter.assert_awaited_once_with(48, FAILURE_KEY)
    task.publisher.publish_batch_completed.assert_awaited_once()
    task.publisher.publish_batch_failed.assert_not_called()


@pytest.mark.asyncio
async def test_redis_down_while_reporting_keeps_the_original_error(task):
    task.process.side_effect = Outage("database down")
    task.get_publisher.side_effect = ConnectionError("redis down")

    with pytest.raises(Outage, match="database down"):
        await campaign_tasks.process_campaign_batch({}, 48)

    task.db.update_campaign.assert_not_called()


@pytest.mark.asyncio
async def test_batch_without_a_job_id_is_still_reported(task):
    task.process.side_effect = Outage("connection lost")

    with pytest.raises(Outage):
        await campaign_tasks.process_campaign_batch(None, 48)

    sent = task.publisher.publish_batch_failed.await_args.kwargs
    assert sent["metadata"] == {"batch_id": None}


# --- the orchestrator ------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_batch_schedules_the_next_one(failing):
    s = failing
    await s.orchestrator._schedule_next_batch(48)

    await s.orchestrator._handle_event(failed("job-1"))

    assert await eventually(lambda: s.enqueue.await_count == 2)
    assert s.campaign.state == "running"
    assert s.campaign.orchestrator_metadata == {FAILURE_KEY: 1}


def test_wait_between_failed_batches_grows():
    delay = campaign_orchestrator.batch_retry_delay
    assert [delay(15, count) for count in range(1, 5)] == [15, 30, 60, 120]


@pytest.mark.asyncio
async def test_no_other_event_starts_a_batch_during_the_wait(failing, monkeypatch):
    s = failing
    monkeypatch.setattr(
        type(s.orchestrator), "BATCH_RETRY_BASE_DELAY_SECONDS", 60, raising=False
    )
    await s.orchestrator._schedule_next_batch(48)
    await s.orchestrator._handle_event(failed("job-1"))

    await s.orchestrator._handle_event(CallCompletedEvent(campaign_id=48))
    await s.orchestrator._check_stale_campaigns()

    assert s.enqueue.await_count == 1
    assert s.db.record_campaign_batch_failure.await_count == 1
    await s.orchestrator.shutdown()
    assert not s.orchestrator._batch_retries


@pytest.mark.asyncio
async def test_repeated_failures_stop_after_the_limit(failing):
    s = failing
    await s.orchestrator._schedule_next_batch(48)
    for number in range(1, MAX_FAILURES + 1):
        assert await eventually(lambda: s.enqueue.await_count == number)
        await s.orchestrator._handle_event(failed(f"job-{number}"))

    assert s.campaign.state == "paused"
    await asyncio.sleep(0.05)
    assert s.enqueue.await_count == MAX_FAILURES
    assert 48 not in s.orchestrator._batch_in_progress
    assert 48 not in s.orchestrator._batch_retries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        pytest.param({}, {}, id="finished"),
        pytest.param({"waiting_for_capacity": True}, {}, id="waiting-for-capacity"),
        pytest.param({"interrupted": True}, {FAILURE_KEY: 4}, id="interrupted"),
    ],
)
async def test_only_a_finished_batch_resets_the_count(failing, metadata, expected):
    s = failing
    s.campaign.orchestrator_metadata = {FAILURE_KEY: 4}

    await s.orchestrator._handle_event(
        BatchCompletedEvent(campaign_id=48, metadata=metadata)
    )

    assert s.campaign.orchestrator_metadata == expected
    await s.orchestrator.shutdown()


@pytest.mark.asyncio
async def test_failed_reset_still_schedules_the_next_batch(failing):
    s = failing
    s.campaign.orchestrator_metadata = {FAILURE_KEY: 1}
    s.db.reset_campaign_metadata_counter.side_effect = Outage("database down")

    await s.orchestrator._handle_event(BatchCompletedEvent(campaign_id=48))

    s.enqueue.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("together", [True, False])
async def test_two_failure_events_start_one_batch(failing, together):
    s = failing
    await s.orchestrator._schedule_next_batch(48)

    if together:
        await asyncio.gather(
            s.orchestrator._handle_event(failed("job-1")),
            s.orchestrator._handle_event(failed("job-1")),
        )
    else:
        await s.orchestrator._handle_event(failed("job-1"))
        await s.orchestrator._handle_event(failed("job-1"))

    assert await eventually(lambda: s.enqueue.await_count == 2)
    await asyncio.sleep(0.05)
    assert s.enqueue.await_count == 2
    assert s.campaign.orchestrator_metadata == {FAILURE_KEY: 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_id", ["job-1", None])
async def test_late_failure_of_an_old_batch_leaves_the_running_one_alone(
    failing, batch_id
):
    s = failing
    await s.orchestrator._schedule_next_batch(48)
    s.orchestrator._clear_campaign_state(48)
    await s.orchestrator._schedule_next_batch(48)

    await s.orchestrator._handle_event(failed(batch_id))
    await asyncio.sleep(0.05)

    assert s.enqueue.await_count == 2
    assert 48 in s.orchestrator._batch_in_progress
    s.db.record_campaign_batch_failure.assert_not_awaited()


@pytest.mark.asyncio
async def test_failure_seen_by_a_restarted_orchestrator_is_retried(failing):
    s = failing
    s.campaign.orchestrator_metadata = {FAILURE_KEY: 3}

    await s.orchestrator._handle_event(failed("job-from-before-the-restart"))

    assert await eventually(lambda: s.enqueue.await_count == 1)
    assert s.campaign.orchestrator_metadata == {FAILURE_KEY: 4}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["paused", "failed", "completed"])
async def test_failure_of_a_stopped_campaign_schedules_nothing(failing, state):
    s = failing
    await s.orchestrator._schedule_next_batch(48)
    s.campaign.state = state

    await s.orchestrator._handle_event(failed("job-1"))
    await asyncio.sleep(0.05)

    assert s.enqueue.await_count == 1
    assert s.campaign.state == state
    assert 48 not in s.orchestrator._batch_in_progress


@pytest.mark.asyncio
async def test_database_down_while_counting_still_retries(failing):
    s = failing
    s.db.record_campaign_batch_failure.side_effect = Outage("database down")
    await s.orchestrator._schedule_next_batch(48)

    await s.orchestrator._handle_event(failed("job-1"))

    assert await eventually(lambda: s.enqueue.await_count == 2)


@pytest.mark.asyncio
async def test_unreported_failure_is_picked_up_by_the_stale_check(failing):
    s = failing
    await s.orchestrator._schedule_next_batch(48)

    await s.orchestrator._check_stale_campaigns()
    assert s.enqueue.await_count == 1

    s.orchestrator._batch_in_progress[48] = datetime.now(UTC) - timedelta(minutes=6)
    await s.orchestrator._check_stale_campaigns()
    assert s.enqueue.await_count == 2


@pytest.mark.asyncio
async def test_pause_and_resume_during_the_wait_start_one_batch(failing, monkeypatch):
    s = failing
    monkeypatch.setattr(
        type(s.orchestrator), "BATCH_RETRY_BASE_DELAY_SECONDS", 0.05, raising=False
    )
    await s.orchestrator._schedule_next_batch(48)
    await s.orchestrator._handle_event(failed("job-1"))

    s.campaign.state = "paused"
    await s.orchestrator._check_stale_campaigns()
    s.campaign.state = "running"
    await s.orchestrator._check_stale_campaigns()
    await asyncio.sleep(0.15)

    assert s.enqueue.await_count == 2


@pytest.mark.asyncio
async def test_campaign_paused_during_the_wait_stays_paused(failing, monkeypatch):
    s = failing
    monkeypatch.setattr(
        type(s.orchestrator), "BATCH_RETRY_BASE_DELAY_SECONDS", 0.05, raising=False
    )
    await s.orchestrator._schedule_next_batch(48)
    await s.orchestrator._handle_event(failed("job-1"))
    s.campaign.state = "paused"
    await asyncio.sleep(0.15)

    assert s.enqueue.await_count == 1
    assert not s.orchestrator._batch_retries


@pytest.mark.asyncio
async def test_failed_retry_scheduling_is_picked_up_by_the_stale_check(failing):
    s = failing
    await s.orchestrator._schedule_next_batch(48)
    s.enqueue.side_effect = [Outage("redis down"), SimpleNamespace(job_id="job-2")]
    await s.orchestrator._handle_event(failed("job-1"))
    assert await eventually(lambda: s.enqueue.await_count == 2)
    assert await eventually(lambda: 48 not in s.orchestrator._processing_locks)

    await s.orchestrator._check_stale_campaigns()

    assert s.enqueue.await_count == 3
    assert s.orchestrator._batch_job_ids[48] == "job-2"


@pytest.mark.asyncio
async def test_failure_of_one_campaign_does_not_hold_up_another(failing, monkeypatch):
    s = failing
    monkeypatch.setattr(
        type(s.orchestrator), "BATCH_RETRY_BASE_DELAY_SECONDS", 60, raising=False
    )
    await s.orchestrator._schedule_next_batch(48)
    await s.orchestrator._handle_event(failed("job-1"))

    await s.orchestrator._schedule_next_batch(49)

    assert [call.args[1] for call in s.enqueue.await_args_list] == [48, 49]
    await s.orchestrator.shutdown()


# --- both together, on a real database -------------------------------------


@pytest.fixture
def live(campaign_data, dispatcher, no_wait, monkeypatch):
    """Batch job and orchestrator joined by an in-memory event channel."""
    instance, seen = dispatcher
    events, jobs = [], []

    async def enqueue(function, campaign_id, batch_size):
        if campaign_id == campaign_data.campaign.id:
            jobs.append(f"job-{len(jobs) + 1}")
            return SimpleNamespace(job_id=jobs[-1])

    async def publish_failed(**fields):
        events.append(BatchFailedEvent(**fields))

    async def publish_completed(metadata=None, **fields):
        events.append(BatchCompletedEvent(metadata=metadata or {}, **fields))

    publisher = SimpleNamespace(
        publish_batch_failed=publish_failed, publish_batch_completed=publish_completed
    )
    monkeypatch.setattr(
        campaign_tasks,
        "get_campaign_event_publisher",
        AsyncMock(return_value=publisher),
    )
    monkeypatch.setattr(campaign_tasks, "campaign_call_dispatcher", instance)
    monkeypatch.setattr(campaign_orchestrator, "enqueue_job", enqueue)
    monkeypatch.setattr(
        campaign_orchestrator,
        "circuit_breaker",
        SimpleNamespace(is_circuit_open=AsyncMock(return_value=(False, None))),
    )
    orchestrator = campaign_orchestrator.CampaignOrchestrator(AsyncMock())
    orchestrator.publisher = SimpleNamespace(publish_campaign_completed=AsyncMock())
    campaign = campaign_data.campaign

    async def run_batch(batch_size=20):
        try:
            await campaign_tasks.process_campaign_batch(
                {"job_id": jobs[-1]}, campaign.id, batch_size
            )
        except Outage:
            pass
        while events:
            await orchestrator._handle_event(events.pop(0))

    async def saved():
        return await db_client.get_campaign(campaign.id, campaign.organization_id)

    return SimpleNamespace(
        campaign=campaign,
        dispatcher=instance,
        seen=seen,
        jobs=jobs,
        orchestrator=orchestrator,
        run_batch=run_batch,
        saved=saved,
    )


async def dialled_contacts(sessions, campaign_id):
    async with sessions() as session:
        return list(
            await session.scalars(
                select(WorkflowRunModel.queued_run_id).where(
                    WorkflowRunModel.campaign_id == campaign_id
                )
            )
        )


async def contact_states(sessions, campaign_id):
    async with sessions() as session:
        return dict(
            (
                await session.execute(
                    select(QueuedRunModel.id, QueuedRunModel.state).where(
                        QueuedRunModel.campaign_id == campaign_id
                    )
                )
            ).all()
        )


@pytest.mark.asyncio
async def test_batch_failing_half_way_dials_every_contact_once(
    live, sessions, monkeypatch
):
    real_update = db_client.update_queued_run
    broken = []

    async def update_queued_run(*args, **kwargs):
        if not broken:
            broken.append(True)
            raise Outage("connection lost")
        return await real_update(*args, **kwargs)

    real_dispatch = live.dispatcher.dispatch_call
    dispatched = []

    async def dispatch_call(queued_run, *args, **kwargs):
        dispatched.append(queued_run.id)
        if len(dispatched) == 3:
            # Not dialled, and marking the contact failed breaks as well.
            raise Outage("connection lost")
        return await real_dispatch(queued_run, *args, **kwargs)

    monkeypatch.setattr(db_client, "update_queued_run", update_queued_run)
    monkeypatch.setattr(live.dispatcher, "dispatch_call", dispatch_call)

    await live.orchestrator._schedule_next_batch(live.campaign.id)
    await live.run_batch()
    assert broken, "the batch was meant to fail half-way"
    assert (await live.saved()).state == "running"

    assert await eventually(lambda: len(live.jobs) == 2)
    await live.run_batch()

    dialled = await dialled_contacts(sessions, live.campaign.id)
    assert len(dialled) == len(set(dialled)) == 10
    assert set((await contact_states(sessions, live.campaign.id)).values()) == {
        "processed"
    }


@pytest.mark.asyncio
async def test_outage_past_the_limit_pauses_and_resume_calls_the_rest(
    live, sessions, monkeypatch
):
    from api.services.campaign.runner import campaign_runner_service

    real_provider = live.dispatcher.get_provider_for_campaign
    monkeypatch.setattr(
        live.dispatcher,
        "get_provider_for_campaign",
        AsyncMock(side_effect=Outage("connection lost")),
    )
    await live.orchestrator._schedule_next_batch(live.campaign.id)
    for number in range(1, MAX_FAILURES + 1):
        assert await eventually(lambda: len(live.jobs) == number)
        assert (await live.saved()).state == "running"
        await live.run_batch()

    saved = await live.saved()
    assert saved.state == "paused"
    assert FAILURE_KEY not in saved.orchestrator_metadata
    entry = saved.logs[-1]
    assert entry["event"] == "batch_failures_paused"
    assert entry["details"] == {
        "error": "connection lost",
        "consecutive_failures": MAX_FAILURES,
    }

    monkeypatch.setattr(live.dispatcher, "get_provider_for_campaign", real_provider)
    await campaign_runner_service.resume_campaign(live.campaign.id)
    await live.orchestrator._schedule_next_batch(live.campaign.id)
    assert len(live.jobs) == MAX_FAILURES + 1
    await live.run_batch()

    dialled = await dialled_contacts(sessions, live.campaign.id)
    assert len(dialled) == len(set(dialled)) == 10


@pytest.mark.asyncio
async def test_count_is_kept_with_the_campaign_and_cleared_by_success(
    live, monkeypatch
):
    real_provider = live.dispatcher.get_provider_for_campaign
    broken = AsyncMock(side_effect=Outage("connection lost"))
    monkeypatch.setattr(live.dispatcher, "get_provider_for_campaign", broken)
    await live.orchestrator._schedule_next_batch(live.campaign.id)
    for number in (1, 2):
        assert await eventually(lambda: len(live.jobs) == number)
        await live.run_batch()
    assert (await live.saved()).orchestrator_metadata[FAILURE_KEY] == 2
    assert await eventually(lambda: len(live.jobs) == 3)

    monkeypatch.setattr(live.dispatcher, "get_provider_for_campaign", real_provider)
    await live.run_batch(batch_size=2)

    saved = await live.saved()
    assert saved.state == "running"
    assert not saved.orchestrator_metadata.get(FAILURE_KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [Outage("redis down"), None])
async def test_success_clears_the_count_when_its_event_is_lost(
    live, monkeypatch, error
):
    real_provider = live.dispatcher.get_provider_for_campaign
    broken = AsyncMock(side_effect=Outage("connection lost"))
    monkeypatch.setattr(live.dispatcher, "get_provider_for_campaign", broken)
    await live.orchestrator._schedule_next_batch(live.campaign.id)
    await live.run_batch()
    assert (await live.saved()).orchestrator_metadata[FAILURE_KEY] == 1
    assert await eventually(lambda: len(live.jobs) == 2)

    # Redis is down, or nobody is subscribed and the event vanishes without an error.
    publisher = await campaign_tasks.get_campaign_event_publisher()
    lost = AsyncMock(side_effect=error)
    monkeypatch.setattr(publisher, "publish_batch_completed", lost)
    monkeypatch.setattr(live.dispatcher, "get_provider_for_campaign", real_provider)
    await live.run_batch(batch_size=2)

    lost.assert_awaited_once()
    assert not (await live.saved()).orchestrator_metadata.get(FAILURE_KEY)


@pytest.mark.asyncio
async def test_batch_of_a_paused_campaign_keeps_the_count(live, monkeypatch):
    broken = AsyncMock(side_effect=Outage("connection lost"))
    monkeypatch.setattr(live.dispatcher, "get_provider_for_campaign", broken)
    await live.orchestrator._schedule_next_batch(live.campaign.id)
    for number in range(1, MAX_FAILURES):
        assert await eventually(lambda: len(live.jobs) == number)
        await live.run_batch()
    assert await eventually(lambda: len(live.jobs) == MAX_FAILURES)

    # The next job is already queued when the user pauses, so it handles nobody.
    await db_client.update_campaign(campaign_id=live.campaign.id, state="paused")
    result = AsyncMock(wraps=live.dispatcher.process_batch_result)
    monkeypatch.setattr(live.dispatcher, "process_batch_result", result)
    await live.run_batch()

    result.assert_awaited_once()
    assert broken.await_count == MAX_FAILURES - 1
    saved = await live.saved()
    assert saved.state == "paused"
    assert saved.orchestrator_metadata[FAILURE_KEY] == MAX_FAILURES - 1


@pytest.mark.asyncio
async def test_failure_count_respects_state_and_organization(campaign_data):
    campaign = campaign_data.campaign
    count = lambda organization_id: db_client.record_campaign_batch_failure(  # noqa: E731
        campaign.id, organization_id, error="connection lost", max_consecutive=2
    )
    other_org = campaign.organization_id + 1

    assert await count(other_org) is None
    await db_client.update_campaign(campaign_id=campaign.id, state="paused")
    assert await count(campaign.organization_id) is None
    saved = await db_client.get_campaign(campaign.id, campaign.organization_id)
    assert not saved.orchestrator_metadata.get(FAILURE_KEY)
    assert not saved.logs

    # Two reports at once are both counted, and only one of them pauses.
    await db_client.update_campaign(campaign_id=campaign.id, state="running")
    counts = await asyncio.gather(*(count(campaign.organization_id) for _ in range(3)))
    assert sorted(counts, key=lambda value: value or 9) == [1, 2, None]
    saved = await db_client.get_campaign(campaign.id, campaign.organization_id)
    assert saved.state == "paused"
    assert len(saved.logs) == 1
