"""Dial-boundary admission and ownership under concurrent/cancelled setup."""

import asyncio
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from api.routes.campaign import (
    CreateCampaignRequest,
    UpdateCampaignRequest,
    _validate_dial_rate,
    _validate_max_concurrency,
    update_campaign,
)
from api.services.call_concurrency import CallConcurrencySlot
from api.services.call_concurrency.rate_limiter import RateLimiter
from api.services.campaign.campaign_call_dispatcher import CampaignCallDispatcher
from api.services.campaign.errors import (
    CampaignDispatchPaused,
    ConcurrentSlotAcquisitionError,
)
from api.services.enterprise import OutboundPolicyError, enterprise
from api.tasks.function_names import FunctionNames

MODULE = "api.services.campaign.campaign_call_dispatcher"


@pytest.fixture
def setup_call():
    dispatcher = CampaignCallDispatcher()
    campaign = SimpleNamespace(
        id=48,
        organization_id=206,
        workflow_id=249,
        created_by=1,
        telephony_configuration_id=55,
        rate_limit_per_second=1,
        state="running",
        orchestrator_metadata={"max_concurrency": 200},
    )
    row = SimpleNamespace(
        id=1, source_uuid="test", context_variables={"phone_number": "+15550000001"}
    )
    run = SimpleNamespace(id=100, logs={})
    slot = CallConcurrencySlot(
        organization_id=206,
        slot_id="slot",
        max_concurrent=200,
        source="campaign:48",
        scope_key="campaign:48",
    )
    provider = SimpleNamespace(
        PROVIDER_NAME="ari",
        WEBHOOK_ENDPOINT="ari",
        from_numbers=["cli-1", "cli-2"],
        initiate_call=AsyncMock(
            return_value=SimpleNamespace(provider_metadata={}, call_id="call")
        ),
    )
    db = MagicMock()
    for name in (
        "update_workflow_run",
        "update_queued_run",
        "mark_campaign_run_dispatched",
        "return_processing_queued_runs_without_workflow",
    ):
        setattr(db, name, AsyncMock())
    db.get_workflow = AsyncMock(return_value=SimpleNamespace(id=249))
    db.get_campaign_by_id = AsyncMock(return_value=campaign)
    db.get_campaign = AsyncMock(return_value=campaign)
    db.create_workflow_run = AsyncMock(return_value=run)
    db.claim_queued_runs_for_processing = AsyncMock(return_value=[row])
    concurrency = SimpleNamespace(
        bind_workflow_run=AsyncMock(),
        release_workflow_run_slot=AsyncMock(),
        release_slot=AsyncMock(),
        available_slots=AsyncMock(return_value=200),
    )
    limiter = SimpleNamespace(
        select_from_number=AsyncMock(return_value="cli-1"),
        acquire_token=AsyncMock(return_value=True),
        get_next_available_slot=AsyncMock(return_value=0.01),
    )
    with (
        patch(f"{MODULE}.db_client", db),
        patch("api.services.workflow_run_failure.db_client", db),
        patch(
            "api.services.workflow.disposition_mapping.get_disposition_mapping",
            AsyncMock(return_value={}),
        ) as mapping,
        patch("api.tasks.arq.enqueue_job", new_callable=AsyncMock) as enqueue,
        patch.object(
            enterprise(), "outbound_policy", AsyncMock(return_value=None)
        ) as policy,
        patch(f"{MODULE}.call_concurrency", concurrency),
        patch(f"{MODULE}.rate_limiter", limiter),
        patch(
            f"{MODULE}.get_backend_endpoints",
            AsyncMock(return_value=("http://test", None)),
        ),
        patch(
            f"{MODULE}.prepare_workflow_run_inputs",
            AsyncMock(return_value=SimpleNamespace(definition_id=1)),
        ),
        patch(
            f"{MODULE}.authorize_workflow_run_start",
            AsyncMock(return_value=SimpleNamespace(has_quota=True)),
        ),
        patch(
            f"{MODULE}.circuit_breaker",
            SimpleNamespace(
                record_and_evaluate=AsyncMock(), pause_on_provider_error=AsyncMock()
            ),
        ) as breaker,
        patch.object(
            dispatcher, "get_provider_for_campaign", AsyncMock(return_value=provider)
        ),
        patch.object(
            dispatcher, "acquire_concurrent_slot", AsyncMock(return_value=slot)
        ),
    ):
        yield SimpleNamespace(
            mapping=mapping,
            enqueue=enqueue,
            policy=policy,
            dispatcher=dispatcher,
            campaign=campaign,
            row=row,
            run=run,
            slot=slot,
            provider=provider,
            db=db,
            concurrency=concurrency,
            limiter=limiter,
            breaker=breaker,
        )


@pytest.mark.asyncio
async def test_campaign_pause_during_rate_wait_defers_contact_and_releases_capacity(
    setup_call,
):
    s = setup_call

    async def rate_wait(*args, **kwargs):
        # The dispatch input remains stale/running; only the fresh DB read sees
        # the pause committed by another worker.
        s.db.get_campaign.return_value = SimpleNamespace(state="paused")
        return 0.01

    s.limiter.acquire_token.return_value = False
    s.limiter.get_next_available_slot.side_effect = rate_wait
    assert await s.dispatcher.process_batch(s.campaign.id) == 0
    assert s.campaign.state == "running"
    assert s.db.get_campaign.await_count == 3
    s.db.get_campaign.assert_awaited_with(48, 206)
    s.provider.initiate_call.assert_not_awaited()
    s.concurrency.release_workflow_run_slot.assert_awaited_once_with(100)
    s.concurrency.release_slot.assert_awaited_once_with(s.slot)
    s.db.update_queued_run.assert_awaited_once_with(queued_run_id=1, state="queued")
    assert (
        s.db.update_workflow_run.call_args.kwargs["logs"]["campaign_dispatch"][
            "outcome"
        ]
        == "not_started"
    )


@pytest.mark.asyncio
async def test_campaign_state_lookup_failure_defers_instead_of_dialing(setup_call):
    s = setup_call
    s.db.get_campaign.side_effect = RuntimeError("DB unavailable")
    assert await s.dispatcher.process_batch(s.campaign.id) == 0
    s.provider.initiate_call.assert_not_awaited()
    s.db.update_queued_run.assert_awaited_once_with(queued_run_id=1, state="queued")
    s.concurrency.release_slot.assert_awaited_once_with(s.slot)


@pytest.mark.asyncio
async def test_already_paused_campaign_does_not_create_a_workflow_run(setup_call):
    s = setup_call
    s.db.get_campaign.return_value = SimpleNamespace(state="paused")
    assert await s.dispatcher.process_batch(s.campaign.id) == 0
    s.db.create_workflow_run.assert_not_awaited()
    s.provider.initiate_call.assert_not_awaited()
    s.db.update_queued_run.assert_awaited_once_with(queued_run_id=1, state="queued")
    s.concurrency.release_slot.assert_awaited_once_with(s.slot)


@pytest.mark.asyncio
async def test_campaign_lookup_error_is_logged_and_preserves_cause(setup_call):
    s = setup_call
    error = RuntimeError("DB unavailable")
    s.db.get_campaign.side_effect = error
    with patch(f"{MODULE}.logger") as logger:
        with pytest.raises(CampaignDispatchPaused) as caught:
            await s.dispatcher.dispatch_call(s.row, s.campaign, s.slot)
    assert caught.value.__cause__ is error
    logger.error.assert_called_once()
    assert logger.error.call_args.args[1:] == (48, 206, "RuntimeError")


@pytest.mark.asyncio
async def test_carrier_account_error_uses_same_campaign_pause_handler(setup_call):
    s = setup_call
    error = HTTPException(status_code=401, detail="Rejected by carrier")
    s.provider.initiate_call.side_effect = error
    assert await s.dispatcher.process_batch(s.campaign.id) == 0
    s.breaker.pause_on_provider_error.assert_awaited_once_with(
        organization_id=206,
        workflow_run_id=100,
        provider="ari",
        service="telephony",
        exception=error,
    )
    s.concurrency.release_slot.assert_awaited_once_with(s.slot)


@pytest.mark.asyncio
async def test_cancellation_during_provider_pause_retains_known_rejection(setup_call):
    s = setup_call
    error = HTTPException(status_code=401, detail="Rejected by carrier")
    s.provider.initiate_call.side_effect = error
    entered, release, persisted = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def pause(**kwargs):
        entered.set()
        await release.wait()
        persisted.set()

    s.breaker.pause_on_provider_error.side_effect = pause
    task = asyncio.create_task(s.dispatcher.dispatch_call(s.row, s.campaign, s.slot))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert persisted.is_set()
        update = s.db.update_workflow_run.await_args.kwargs
        assert update["logs"]["campaign_dispatch"]["outcome"] == "failed"
        assert "call_initiation_uncertain" not in update["gathered_context"]
        assert s.db.update_queued_run.await_args.kwargs["state"] == "failed"
        s.concurrency.release_workflow_run_slot.assert_awaited_once_with(100)
        s.concurrency.release_slot.assert_awaited_once_with(s.slot)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)


@pytest.mark.asyncio
async def test_rate_admission_follows_capacity_and_preparation(setup_call):
    s = setup_call
    events = []

    async def acquire(*args, **kwargs):
        events.append("capacity")
        await asyncio.sleep(0.01)
        return s.slot

    async def create(**kwargs):
        events.append("prepare")
        return s.run

    async def token(*args, **kwargs):
        events.append("token")
        assert kwargs["scope_key"] == "campaign:48"
        return True

    async def dial(**kwargs):
        events.append("dial")
        return SimpleNamespace(provider_metadata={}, call_id="call")

    s.dispatcher.acquire_concurrent_slot.side_effect = acquire
    s.db.create_workflow_run.side_effect = create
    s.limiter.acquire_token.side_effect = token
    s.provider.initiate_call.side_effect = dial
    assert await s.dispatcher.process_batch(48) == 1
    assert events == ["capacity", "prepare", "token", "dial"]
    s.limiter.select_from_number.assert_awaited_once_with(206, 55, ["cli-1", "cli-2"])
    s.concurrency.release_slot.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_contention_waits_on_same_scope_without_dropping_contact(setup_call):
    s = setup_call
    s.limiter.acquire_token.side_effect = [False, False, True]
    assert await s.dispatcher.process_batch(48) == 1
    for call in s.limiter.get_next_available_slot.await_args_list:
        assert call.kwargs["scope_key"] == "campaign:48"
    s.db.update_queued_run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["prepare", "rate", "campaign_check", "provider"])
async def test_cancelled_setup_releases_only_when_no_provider_request_started(
    setup_call, where
):
    s = setup_call
    carrier_dial = s.provider.initiate_call
    target = {
        "prepare": s.db.get_workflow,
        "rate": s.limiter.acquire_token,
        "campaign_check": s.db.get_campaign,
        "provider": s.provider.initiate_call,
    }[where]
    target.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await s.dispatcher.dispatch_call(s.row, s.campaign, s.slot)
    if where == "provider":
        s.concurrency.release_slot.assert_not_awaited()
        assert s.db.update_queued_run.await_args.kwargs["state"] == "failed"
        assert s.db.update_workflow_run.await_args.kwargs["gathered_context"][
            "call_initiation_uncertain"
        ]
        recovery = s.db.update_workflow_run.await_args.kwargs["logs"][
            "campaign_dispatch"
        ]
        assert recovery["outcome"] == "uncertain"
        assert datetime.fromisoformat(recovery["uncertain_at"]).tzinfo is not None
    else:
        s.concurrency.release_slot.assert_awaited_once_with(s.slot)
        carrier_dial.assert_not_awaited()
        if where in {"rate", "campaign_check"}:
            assert s.db.update_queued_run.await_args.kwargs["state"] == "queued"


@pytest.mark.asyncio
async def test_dial_rate_timeout_requeues_and_releases(setup_call):
    s = setup_call
    s.limiter.acquire_token.return_value = False
    s.dispatcher.CAPACITY_WAIT_TIMEOUT = 0
    assert await s.dispatcher.process_batch(48) == 0
    assert s.db.update_queued_run.await_args.kwargs["state"] == "queued"
    s.concurrency.release_slot.assert_awaited_once()
    s.provider.initiate_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_concurrency_is_not_a_failed_contact(setup_call):
    s = setup_call
    s.dispatcher.acquire_concurrent_slot.side_effect = ConcurrentSlotAcquisitionError(
        206, 48, 30
    )
    assert await s.dispatcher.process_batch(48) == 0
    s.db.update_queued_run.assert_not_awaited()
    s.db.return_processing_queued_runs_without_workflow.assert_awaited_once_with([1])


@pytest.mark.asyncio
async def test_batch_deadline_defers_claims_without_failing_campaign(setup_call):
    s = setup_call
    s.dispatcher.BATCH_TIMEOUT = 0.01

    async def capacity(*args, **kwargs):
        await asyncio.Event().wait()

    s.dispatcher.acquire_concurrent_slot.side_effect = capacity
    assert await s.dispatcher.process_batch(48) == 0
    s.db.return_processing_queued_runs_without_workflow.assert_awaited_once_with([1])
    s.db.update_queued_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_dial_does_not_cancel_an_independent_contact(setup_call):
    s = setup_call
    s.db.claim_queued_runs_for_processing.return_value = [
        s.row,
        SimpleNamespace(
            id=2, source_uuid="second", context_variables=s.row.context_variables
        ),
    ]
    s.provider.initiate_call.side_effect = [
        HTTPException(400, "provider rejected call"),
        SimpleNamespace(provider_metadata={}, call_id="call"),
    ]
    assert await s.dispatcher.process_batch(48) == 1
    assert s.provider.initiate_call.await_count == 2
    s.concurrency.release_slot.assert_awaited_once()
    s.breaker.record_and_evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_error_persistence_still_releases_unstarted_slot(setup_call):
    s = setup_call
    s.limiter.acquire_token.side_effect = RuntimeError("setup failed")
    s.db.update_workflow_run.side_effect = RuntimeError("database unavailable")
    with pytest.raises(RuntimeError):
        await s.dispatcher.dispatch_call(s.row, s.campaign, s.slot)
    s.concurrency.release_slot.assert_awaited_once()
    s.provider.initiate_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_acceptance_persistence_error_keeps_live_capacity(setup_call):
    s = setup_call
    s.db.update_workflow_run.side_effect = RuntimeError(
        "database temporarily unavailable"
    )
    assert await s.dispatcher.process_batch(48) == 1
    s.concurrency.release_slot.assert_not_awaited()
    s.concurrency.release_workflow_run_slot.assert_not_awaited()


@pytest.mark.asyncio
async def test_setup_parallelism_is_bounded_and_cleanup_joins_all_siblings(setup_call):
    s = setup_call
    rows = [SimpleNamespace(id=i) for i in range(20)]
    s.db.claim_queued_runs_for_processing.return_value = rows
    s.dispatcher.SETUP_CONCURRENCY = 3
    active = peak = 0
    entered = asyncio.Event()

    async def dial(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if peak == 3:
            entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1

    async def return_claims(ids):
        assert active == 0
        assert ids == list(range(20))

    s.dispatcher.dispatch_call = AsyncMock(side_effect=dial)
    s.db.return_processing_queued_runs_without_workflow.side_effect = return_claims
    task = asyncio.create_task(s.dispatcher.process_batch(48))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert peak == 3


@pytest.mark.asyncio
async def test_provider_without_caller_ids_can_dial_when_ready(setup_call):
    s = setup_call
    s.provider.from_numbers = []
    s.limiter.select_from_number.return_value = None
    assert await s.dispatcher.process_batch(48) == 1
    assert s.provider.initiate_call.await_args.kwargs["from_number"] is None


def test_request_supports_200_concurrent_and_integer_dial_rate():
    request = CreateCampaignRequest(
        name="test",
        workflow_id=1,
        source_type="csv",
        source_id="x",
        max_concurrency=200,
        rate_limit_per_second=4,
    )
    assert request.max_concurrency == 200
    for rate in (0, -1, 1.5, True):
        with pytest.raises(ValidationError):
            UpdateCampaignRequest(rate_limit_per_second=rate)


@pytest.mark.asyncio
async def test_rate_and_concurrency_enforce_org_limit_only():
    with (
        patch(
            "api.routes.campaign._get_org_concurrent_limit", AsyncMock(return_value=200)
        ),
        patch("api.routes.campaign._get_from_numbers_count", AsyncMock(return_value=2)),
    ):
        await _validate_dial_rate(4, 206)
        assert await _validate_max_concurrency(200, 206, 55)
        with pytest.raises(HTTPException):
            await _validate_dial_rate(201, 206)
        with pytest.raises(HTTPException):
            await _validate_max_concurrency(201, 206, 55)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, expected",
    [
        (
            {"rate_limit_per_second": 4},
            {"settings": {"rate_limit_per_second": 4}, "metadata_patch": {}},
        ),
        (
            {"max_concurrency": None},
            {"settings": {}, "metadata_patch": {"max_concurrency": None}},
        ),
        ({"name": "renamed"}, {"settings": {"name": "renamed"}, "metadata_patch": {}}),
    ],
)
async def test_update_round_trips_rate_and_preserves_omitted_settings(body, expected):
    campaign = SimpleNamespace(
        id=48,
        state="paused",
        workflow_id=249,
        telephony_configuration_id=55,
        orchestrator_metadata={"max_concurrency": 200},
    )
    db = SimpleNamespace(
        get_campaign=AsyncMock(return_value=campaign),
        update_campaign_settings=AsyncMock(),
        get_workflow_name=AsyncMock(return_value="test"),
    )
    with (
        patch("api.routes.campaign.db_client", db),
        patch("api.routes.campaign._validate_dial_rate", AsyncMock()),
        patch(
            "api.routes.campaign._get_campaign_stats", AsyncMock(return_value=(0, 0))
        ),
        patch(
            "api.routes.campaign._get_telephony_configuration_name",
            AsyncMock(return_value="test"),
        ),
        patch("api.routes.campaign._build_campaign_response", return_value="ok"),
    ):
        await update_campaign(
            48,
            UpdateCampaignRequest(**body),
            SimpleNamespace(selected_organization_id=206),
        )
    db.update_campaign_settings.assert_awaited_once_with(
        48, 206, **expected, traffic_split=None
    )


@pytest.mark.asyncio
async def test_actual_dial_starts_remain_limited_after_a_long_capacity_wait(setup_call):
    s = setup_call
    rl = RateLimiter()
    s.campaign.id = uuid.uuid4().int % 10**9
    s.campaign.organization_id = s.campaign.id
    scope = f"campaign:{s.campaign.id}"
    gate = asyncio.Event()
    waiting = asyncio.Event()
    waiters = 0
    starts = []
    s.db.claim_queued_runs_for_processing.return_value = [
        s.row,
        SimpleNamespace(
            id=2, source_uuid="second", context_variables=s.row.context_variables
        ),
    ]

    async def capacity(*args, **kwargs):
        nonlocal waiters
        waiters += 1
        if waiters == 2:
            waiting.set()
        await gate.wait()
        return s.slot

    async def dial(**kwargs):
        starts.append(time.monotonic())
        return SimpleNamespace(provider_metadata={}, call_id="call")

    s.dispatcher.acquire_concurrent_slot.side_effect = capacity
    s.provider.initiate_call.side_effect = dial
    task = None
    try:
        with patch(f"{MODULE}.rate_limiter", rl):
            task = asyncio.create_task(s.dispatcher.process_batch(s.campaign.id))
            await asyncio.wait_for(waiting.wait(), 3)
            # Let an entire rate window pass before both slots become available.
            await asyncio.sleep(1.05)
            gate.set()
            assert await asyncio.wait_for(task, 4) == 2
        assert len(starts) == 2
        assert starts[1] - starts[0] >= 0.95
    finally:
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        redis = await rl._get_redis()
        await redis.delete(
            f"rate_limit:{scope}", f"caller_id_rotation:{s.campaign.organization_id}:55"
        )
        await rl.close()


@pytest.mark.asyncio
async def test_actual_dial_starts_remain_limited_after_slow_campaign_reads(setup_call):
    s = setup_call
    rl = RateLimiter()
    s.campaign.id = uuid.uuid4().int % 10**9
    s.campaign.organization_id = s.campaign.id
    scope = f"campaign:{s.campaign.id}"
    release, both_reading = asyncio.Event(), asyncio.Event()
    prepared_tasks = set()
    reads = 0
    starts = []
    s.db.claim_queued_runs_for_processing.return_value = [
        s.row,
        SimpleNamespace(
            id=2, source_uuid="second", context_variables=s.row.context_variables
        ),
    ]

    async def create_run(**kwargs):
        prepared_tasks.add(asyncio.current_task())
        return s.run

    async def read_campaign(*args):
        nonlocal reads
        if asyncio.current_task() not in prepared_tasks:
            return SimpleNamespace(state="running")
        reads += 1
        if reads == 2:
            both_reading.set()
        await release.wait()
        return SimpleNamespace(state="running")

    async def dial(**kwargs):
        starts.append(time.monotonic())
        return SimpleNamespace(provider_metadata={}, call_id="call")

    s.db.get_campaign.side_effect = read_campaign
    s.db.create_workflow_run.side_effect = create_run
    s.provider.initiate_call.side_effect = dial
    task = None
    try:
        with patch(f"{MODULE}.rate_limiter", rl):
            task = asyncio.create_task(s.dispatcher.process_batch(s.campaign.id))
            await asyncio.wait_for(both_reading.wait(), 3)
            # Both DB reads complete together after a full rate window. Tokens
            # taken before those reads would let the two carrier starts burst.
            await asyncio.sleep(1.05)
            release.set()
            assert await asyncio.wait_for(task, 4) == 2
        assert len(starts) == 2
        assert starts[1] - starts[0] >= 0.95
    finally:
        release.set()
        if task and not task.done():
            task.cancel()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
        redis = await rl._get_redis()
        await redis.delete(
            f"rate_limit:{scope}", f"caller_id_rotation:{s.campaign.organization_id}:55"
        )
        await rl.close()


@pytest.mark.asyncio
async def test_fast_batch_completion_schedules_next_batch_without_duplicate_jobs():
    from api.services.campaign.campaign_event_protocol import BatchCompletedEvent
    from api.services.campaign.campaign_orchestrator import CampaignOrchestrator

    orchestrator = CampaignOrchestrator(MagicMock())
    campaign = SimpleNamespace(
        id=48, organization_id=206, state="running", orchestrator_metadata={}
    )
    with (
        patch("api.services.campaign.campaign_orchestrator.db_client") as db,
        patch(
            "api.services.campaign.campaign_orchestrator.enqueue_job", AsyncMock()
        ) as enqueue,
        patch("api.services.campaign.campaign_orchestrator.circuit_breaker") as breaker,
    ):
        db.get_campaign_by_id = AsyncMock(return_value=campaign)
        db.has_dispatchable_campaign_runs = AsyncMock(return_value=True)
        db.update_campaign = AsyncMock()
        breaker.is_circuit_open = AsyncMock(return_value=(False, None))
        await orchestrator._schedule_next_batch(48)
        await orchestrator._schedule_next_batch(48)
        assert enqueue.await_count == 1
        await orchestrator._handle_event(
            BatchCompletedEvent(campaign_id=48, processed_count=20)
        )
        assert enqueue.await_count == 2


# ─── Batch sizing and bounded cleanup ─────────────────────────────────────


@pytest.mark.asyncio
async def test_batch_without_free_slots_claims_nothing_and_waits(setup_call):
    s = setup_call
    s.concurrency.available_slots.return_value = 0

    result = await s.dispatcher.process_batch_result(48)

    assert result.processed == 0 and result.waiting_for_capacity
    s.db.claim_queued_runs_for_processing.assert_not_awaited()
    s.concurrency.available_slots.assert_awaited_once_with(
        206, scope_key="campaign:48", scope_max_concurrent=200
    )


@pytest.mark.asyncio
async def test_batch_claims_only_as_many_rows_as_free_slots(setup_call):
    s = setup_call
    s.concurrency.available_slots.return_value = 3

    await s.dispatcher.process_batch_result(48, batch_size=20)

    assert s.db.claim_queued_runs_for_processing.await_args.kwargs["limit"] == 3


@pytest.mark.asyncio
async def test_uncapped_campaign_sizes_batch_by_org_capacity_only(setup_call):
    s = setup_call
    s.campaign.orchestrator_metadata = {}
    s.concurrency.available_slots.return_value = 50

    await s.dispatcher.process_batch_result(48, batch_size=20)

    s.concurrency.available_slots.assert_awaited_once_with(
        206, scope_key=None, scope_max_concurrent=None
    )
    assert s.db.claim_queued_runs_for_processing.await_args.kwargs["limit"] == 20


@pytest.mark.asyncio
async def test_unreadable_capacity_falls_back_to_a_full_batch(setup_call):
    s = setup_call
    s.concurrency.available_slots.side_effect = ConnectionError("redis down")

    result = await s.dispatcher.process_batch_result(48, batch_size=20)

    assert not result.waiting_for_capacity
    assert s.db.claim_queued_runs_for_processing.await_args.kwargs["limit"] == 20


@pytest.mark.asyncio
async def test_slow_claim_return_cannot_overrun_the_batch(setup_call):
    s = setup_call
    s.dispatcher.acquire_concurrent_slot.side_effect = ConcurrentSlotAcquisitionError(
        organization_id=206, campaign_id=48, wait_time=30
    )

    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    s.db.return_processing_queued_runs_without_workflow.side_effect = hang
    with patch.object(CampaignCallDispatcher, "CLAIM_RETURN_TIMEOUT", 0.05):
        result = await asyncio.wait_for(s.dispatcher.process_batch_result(48), 2)

    assert result.processed == 0


@pytest.mark.asyncio
async def test_setup_still_running_after_drain_bound_keeps_only_its_claim(setup_call):
    """A setup that may still reach the provider must not have its claim
    returned, or the contact could be dialed twice. Contacts whose setups
    stopped go back to the queue as usual."""
    s = setup_call
    stuck_row = SimpleNamespace(
        id=2, source_uuid="test", context_variables={"phone_number": "+15550000002"}
    )
    s.db.claim_queued_runs_for_processing.return_value = [s.row, stuck_row]
    cancelled, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def second_outlives_cancellation(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
        raise ConcurrentSlotAcquisitionError(
            organization_id=206, campaign_id=48, wait_time=0
        )

    s.dispatcher.acquire_concurrent_slot.side_effect = second_outlives_cancellation
    try:
        with (
            patch.object(CampaignCallDispatcher, "BATCH_TIMEOUT", 0.05),
            patch.object(CampaignCallDispatcher, "DRAIN_TIMEOUT", 0.05),
        ):
            result = await asyncio.wait_for(s.dispatcher.process_batch_result(48), 2)

        assert cancelled.is_set() and result.processed == 0
        s.db.return_processing_queued_runs_without_workflow.assert_awaited_once_with(
            [s.row.id]
        )
    finally:
        release.set()
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_error_escaping_a_setup_fails_the_batch_after_cleanup(setup_call):
    s = setup_call
    s.dispatcher.acquire_concurrent_slot.side_effect = RuntimeError("redis down")
    s.db.update_queued_run.side_effect = RuntimeError("database unavailable")
    with pytest.raises(RuntimeError, match="database unavailable"):
        await s.dispatcher.process_batch_result(48)
    s.db.return_processing_queued_runs_without_workflow.assert_awaited_once_with(
        [s.row.id]
    )


@pytest.mark.asyncio
async def test_orchestrator_waits_for_capacity_instead_of_spinning():
    from api.services.campaign.campaign_event_protocol import (
        BatchCompletedEvent,
        CallCompletedEvent,
    )
    from api.services.campaign.campaign_orchestrator import CampaignOrchestrator

    orchestrator = CampaignOrchestrator(MagicMock())
    campaign = SimpleNamespace(
        id=48, organization_id=206, state="running", orchestrator_metadata={}
    )
    with (
        patch("api.services.campaign.campaign_orchestrator.db_client") as db,
        patch(
            "api.services.campaign.campaign_orchestrator.enqueue_job", AsyncMock()
        ) as enqueue,
        patch("api.services.campaign.campaign_orchestrator.circuit_breaker") as breaker,
        patch.object(orchestrator, "_complete_campaign", AsyncMock()),
    ):
        db.get_campaign_by_id = AsyncMock(return_value=campaign)
        db.has_dispatchable_campaign_runs = AsyncMock(return_value=True)
        db.update_campaign = AsyncMock()
        breaker.is_circuit_open = AsyncMock(return_value=(False, None))
        await orchestrator._schedule_next_batch(48)
        assert enqueue.await_count == 1

        await orchestrator._handle_event(
            BatchCompletedEvent(campaign_id=48, metadata={"waiting_for_capacity": True})
        )
        assert enqueue.await_count == 1
        assert 48 not in orchestrator._batch_in_progress

        # A call of this campaign ending frees a slot: schedule right away.
        await orchestrator._handle_event(
            CallCompletedEvent(campaign_id=48, workflow_run_id=1)
        )
        assert enqueue.await_count == 2

        # An interrupted batch still lets the next one start.
        await orchestrator._handle_event(
            BatchCompletedEvent(campaign_id=48, metadata={"interrupted": True})
        )
        assert enqueue.await_count == 3


@pytest.mark.asyncio
async def test_call_ending_while_a_batch_waits_triggers_one_recheck():
    """A call can report completion before its slot is released, or while a
    batch is running; the waiting batch must not leave that capacity idle
    until the periodic check."""
    from api.services.campaign.campaign_event_protocol import (
        BatchCompletedEvent,
        CallCompletedEvent,
    )
    from api.services.campaign.campaign_orchestrator import CampaignOrchestrator

    orchestrator = CampaignOrchestrator(MagicMock())
    campaign = SimpleNamespace(
        id=48, organization_id=206, state="running", orchestrator_metadata={}
    )
    with (
        patch("api.services.campaign.campaign_orchestrator.db_client") as db,
        patch(
            "api.services.campaign.campaign_orchestrator.enqueue_job", AsyncMock()
        ) as enqueue,
        patch("api.services.campaign.campaign_orchestrator.circuit_breaker") as breaker,
        patch.object(orchestrator, "_complete_campaign", AsyncMock()),
        patch.object(CampaignOrchestrator, "CAPACITY_RECHECK_DELAY_SECONDS", 0),
    ):
        db.get_campaign_by_id = AsyncMock(return_value=campaign)
        db.has_dispatchable_campaign_runs = AsyncMock(return_value=True)
        db.update_campaign = AsyncMock()
        breaker.is_circuit_open = AsyncMock(return_value=(False, None))
        await orchestrator._schedule_next_batch(48)
        assert enqueue.await_count == 1

        # The call ends mid-batch; the batch in progress blocks scheduling.
        await orchestrator._handle_event(
            CallCompletedEvent(campaign_id=48, workflow_run_id=1)
        )
        assert enqueue.await_count == 1

        await orchestrator._handle_event(
            BatchCompletedEvent(campaign_id=48, metadata={"waiting_for_capacity": True})
        )
        await asyncio.wait_for(orchestrator._capacity_rechecks[48], 1)
        assert enqueue.await_count == 2

        # The call end is used up: the next wait does not recheck again.
        await orchestrator._handle_event(
            BatchCompletedEvent(campaign_id=48, metadata={"waiting_for_capacity": True})
        )
        assert 48 not in orchestrator._capacity_rechecks
        assert enqueue.await_count == 2


@pytest.mark.asyncio
async def test_recheck_meeting_another_batch_hands_the_call_end_back():
    """A recheck that finds a batch already running must not lose the call
    end: if that batch also finds no capacity, it rechecks again. A call end
    seen while a recheck is pending is kept for the batch that recheck starts."""
    from api.services.campaign.campaign_event_protocol import (
        BatchCompletedEvent,
        CallCompletedEvent,
    )
    from api.services.campaign.campaign_orchestrator import CampaignOrchestrator

    orchestrator = CampaignOrchestrator(MagicMock())
    campaign = SimpleNamespace(
        id=48, organization_id=206, state="running", orchestrator_metadata={}
    )
    waiting = BatchCompletedEvent(
        campaign_id=48, metadata={"waiting_for_capacity": True}
    )
    with (
        patch("api.services.campaign.campaign_orchestrator.db_client") as db,
        patch(
            "api.services.campaign.campaign_orchestrator.enqueue_job", AsyncMock()
        ) as enqueue,
        patch("api.services.campaign.campaign_orchestrator.circuit_breaker") as breaker,
        patch.object(orchestrator, "_complete_campaign", AsyncMock()),
        patch.object(CampaignOrchestrator, "CAPACITY_RECHECK_DELAY_SECONDS", 0.05),
    ):
        db.get_campaign_by_id = AsyncMock(return_value=campaign)
        db.has_dispatchable_campaign_runs = AsyncMock(return_value=True)
        db.update_campaign = AsyncMock()
        breaker.is_circuit_open = AsyncMock(return_value=(False, None))

        await orchestrator._schedule_next_batch(48)
        await orchestrator._handle_event(
            CallCompletedEvent(campaign_id=48, workflow_run_id=1)
        )
        await orchestrator._handle_event(waiting)
        first = orchestrator._capacity_rechecks[48]
        assert 48 not in orchestrator._calls_ended

        # Another call ends while the recheck is pending; it starts a batch
        # and is remembered, since no second recheck can be armed yet.
        await orchestrator._handle_event(
            CallCompletedEvent(campaign_id=48, workflow_run_id=2)
        )
        assert enqueue.await_count == 2
        assert 48 in orchestrator._calls_ended
        await orchestrator._handle_event(waiting)
        assert orchestrator._capacity_rechecks[48] is first
        assert 48 in orchestrator._calls_ended

        # Another batch is running when the recheck fires: it steps aside.
        orchestrator._batch_in_progress[48] = datetime.now()
        orchestrator._calls_ended.discard(48)
        await asyncio.wait_for(first, 1)
        assert enqueue.await_count == 2
        assert 48 in orchestrator._calls_ended

        # That batch finds no capacity either, so it arms a fresh recheck.
        await orchestrator._handle_event(waiting)
        await asyncio.wait_for(orchestrator._capacity_rechecks[48], 1)
        assert enqueue.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503, 403])
async def test_policy_deferrals_never_consume_a_contact(setup_call, status):
    s = setup_call
    s.db.pause_running_campaign = AsyncMock()
    denial = SimpleNamespace(
        has_quota=False,
        status_code=status,
        retry_after=45,
        error_code="admission_denied",
        error_message="deferred",
    )
    with patch(
        f"{MODULE}.authorize_workflow_run_start", AsyncMock(return_value=denial)
    ):
        assert await s.dispatcher.process_batch(48) == 0
    assert s.db.update_queued_run.await_args.kwargs["state"] == "queued"
    s.concurrency.release_slot.assert_awaited_once()
    s.concurrency.release_workflow_run_slot.assert_awaited_once_with(100)
    s.provider.initiate_call.assert_not_awaited()
    if status == 403:
        s.db.pause_running_campaign.assert_awaited_once_with(48, 206)
    else:
        assert "scheduled_for" in s.db.update_queued_run.await_args.kwargs


@pytest.mark.asyncio
async def test_failed_policy_pause_defers_contact_with_backoff(setup_call):
    s = setup_call
    s.db.pause_running_campaign = AsyncMock(side_effect=RuntimeError("write failed"))
    denial = SimpleNamespace(
        has_quota=False,
        status_code=403,
        error_code="admission_denied",
        error_message="Account unavailable",
    )
    start = datetime.now(UTC)
    with patch(
        f"{MODULE}.authorize_workflow_run_start", AsyncMock(return_value=denial)
    ):
        assert await s.dispatcher.process_batch(48) == 0
    queued = s.db.update_queued_run.await_args.kwargs
    assert queued["state"] == "queued"
    assert (queued["scheduled_for"] - start).total_seconds() >= 60
    s.concurrency.release_slot.assert_awaited_once()
    s.concurrency.release_workflow_run_slot.assert_awaited_once_with(100)
    s.provider.initiate_call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mapping", [{}, {"blocked": "DNC"}])
async def test_blocked_dispatch_never_reaches_provider(setup_call, mapping):
    s = setup_call
    s.mapping.return_value = mapping
    s.policy.side_effect = OutboundPolicyError(
        "Blocked", status_code=409, disposition="blocked"
    )
    assert await s.dispatcher.process_batch(s.campaign.id) == 0
    s.policy.assert_awaited_once_with(
        s.campaign.organization_id, s.row.context_variables["phone_number"]
    )
    s.provider.initiate_call.assert_not_awaited()
    s.limiter.acquire_token.assert_not_awaited()
    s.db.update_workflow_run.assert_awaited_once()
    update = s.db.update_workflow_run.await_args.kwargs
    assert update["gathered_context"] == {
        "error": "Blocked",
        "call_status": "error",
        "call_disposition": "blocked",
        "mapped_call_disposition": mapping.get("blocked", "blocked"),
    }
    assert update["organization_id"] == s.campaign.organization_id
    assert update["logs"]["campaign_dispatch"]["outcome"] == "not_started"
    assert update["logs"]["realtime_feedback_events"]
    assert update["extra"]["workflow_completion"]["integrations_only"]
    s.enqueue.assert_awaited_once_with(
        FunctionNames.PROCESS_WORKFLOW_COMPLETION, s.run.id
    )
    assert s.db.update_queued_run.await_args.kwargs["state"] == "failed"
    s.concurrency.release_workflow_run_slot.assert_awaited_once_with(s.run.id)


@pytest.mark.asyncio
async def test_block_added_during_rate_wait_stops_the_next_attempt(setup_call):
    s = setup_call
    s.policy.side_effect = [
        None,
        OutboundPolicyError("Blocked", status_code=409, disposition="blocked"),
    ]
    s.limiter.acquire_token.side_effect = [False, True]
    assert await s.dispatcher.process_batch(s.campaign.id) == 0
    assert s.policy.await_count == 2
    s.limiter.acquire_token.assert_awaited_once()
    s.provider.initiate_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_policy_defers_instead_of_dropping_the_contact(setup_call):
    s = setup_call
    s.policy.side_effect = OutboundPolicyError(
        "Unavailable", status_code=503, disposition="error"
    )
    start = datetime.now(UTC)
    assert await s.dispatcher.process_batch(s.campaign.id) == 0
    queued = s.db.update_queued_run.await_args.kwargs
    assert queued["state"] == "queued"
    assert (queued["scheduled_for"] - start).total_seconds() >= 60
    s.enqueue.assert_not_awaited()
    s.limiter.acquire_token.assert_not_awaited()
    s.provider.initiate_call.assert_not_awaited()
    s.concurrency.release_workflow_run_slot.assert_awaited_once_with(100)
