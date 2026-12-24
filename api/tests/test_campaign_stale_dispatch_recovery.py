"""Campaign calls the provider never reports on are failed, with a reason."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.db import db_client
from api.db.models import QueuedRunModel, WorkflowRunModel
from api.services.campaign.campaign_call_dispatcher import CampaignCallDispatcher
from api.services.campaign.campaign_orchestrator import CampaignOrchestrator
from api.tests.test_campaign_call_dispatcher import (
    campaign_data as campaign_data,
)
from api.tests.test_campaign_call_dispatcher import (
    finished_campaign as finished_campaign,
)
from api.tests.test_campaign_call_dispatcher import (
    sessions as sessions,
)


async def make_stale(sessions, run_id, *, uncertain=True, **values):
    """Leave the run as a call placed 21 minutes ago that never started.

    ``uncertain``: the dispatcher lost the provider's answer and recorded that.
    Otherwise the provider accepted the call and was never heard from again.
    """
    old = datetime.now(UTC) - timedelta(minutes=21)
    recorded = {
        "gathered_context": {
            "call_initiation_uncertain": True,
            "error": "provider request timed out",
            "call_tags": ["retry"],
        },
        "logs": {"campaign_dispatch": {"uncertain_at": old.isoformat()}},
    }
    async with sessions() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == run_id)
            .values(
                {
                    "state": "initialized",
                    "is_completed": False,
                    "created_at": old,
                    **(recorded if uncertain else {"gathered_context": {}, "logs": {}}),
                    **values,
                }
            )
        )
        await session.commit()


STALE_ERROR = "The provider reported no status for this call."
FAILURE_EVENT = {"type": "rtf-pipeline-error", "payload": {"error": STALE_ERROR}}


async def recover(cutoff=None, **kwargs):
    # The application's sessions expire objects on commit. Fixture sessions
    # keep them loaded, which hides reads made after the commit.
    with patch.object(db_client, "async_session", async_sessionmaker(db_client.engine)):
        return await db_client.recover_stale_campaign_dispatches(
            stale_before=cutoff or datetime.now(UTC) - timedelta(minutes=20),
            error_message=STALE_ERROR,
            failure_event=FAILURE_EVENT,
            **kwargs,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [True, False])
async def test_stale_call_is_failed_with_a_reason_and_frees_its_campaign(
    finished_campaign, sessions, uncertain
):
    s = finished_campaign
    await make_stale(sessions, s.run.id, uncertain=uncertain)
    await db_client.update_queued_run(s.rows[0].id, state="processing")
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None

    assert s.run.id in await recover()
    async with sessions() as session:
        run = await session.get(WorkflowRunModel, s.run.id)
        row = await session.get(QueuedRunModel, s.rows[0].id)
    assert (run.state, run.is_completed, row.state) == ("completed", True, "failed")
    assert run.gathered_context["call_status"] == "failed"
    assert run.logs["campaign_dispatch"]["outcome"] == "stale"
    assert run.logs["realtime_feedback_events"] == [FAILURE_EVENT]
    if uncertain:
        # The dispatcher's own account of what went wrong is kept.
        assert run.gathered_context["error"] == "provider request timed out"
        assert run.gathered_context["call_tags"] == ["retry"]
        assert (
            run.logs["campaign_dispatch"]["reason"]
            == "call_initiation_uncertainty_expired"
        )
    else:
        assert run.gathered_context["error"] == STALE_ERROR
        assert run.logs["campaign_dispatch"]["reason"] == "no_provider_status"
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id)
    assert s.run.id not in await recover()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["fresh", "boundary", "running", "terminal", "callback"]
)
async def test_recovery_preserves_recent_started_and_provider_observed_calls(
    finished_campaign, sessions, case
):
    s = finished_campaign
    cutoff = datetime.now(UTC) - timedelta(minutes=20)
    values = {}
    if case == "fresh":
        values["created_at"] = datetime.now(UTC)
    elif case == "boundary":
        values["created_at"] = cutoff + timedelta(microseconds=1)
    elif case == "running":
        values["state"] = "running"
    elif case == "terminal":
        values.update(state="completed", is_completed=True)
    else:
        values["logs"] = {"telephony_status_callbacks": [{"status": "ringing"}]}
    await make_stale(sessions, s.run.id, **values)
    assert s.run.id not in await recover(cutoff)


@pytest.mark.asyncio
async def test_reported_calls_neither_hold_up_nor_get_locked_by_recovery(
    finished_campaign, sessions
):
    """A call with a callback can stay initialized for good. The scan is
    bounded, so it has to step past such calls, and it has no reason to lock
    them: a late callback for one must not wait on the monitor."""
    s = finished_campaign
    async with sessions() as session:
        reported_a, reported_b, silent = (
            await session.scalars(
                select(WorkflowRunModel.id)
                .where(WorkflowRunModel.campaign_id == s.campaign.id)
                .order_by(WorkflowRunModel.id)
                .limit(3)
            )
        ).all()
    # Older than anything else in the database, so only these three are scanned.
    long_ago = datetime(2000, 1, 1, tzinfo=UTC)
    callbacks = {"telephony_status_callbacks": [{"status": "ringing"}]}
    for run_id in (reported_a, reported_b):
        await make_stale(sessions, run_id, created_at=long_ago, logs=callbacks)
    await make_stale(sessions, silent, created_at=long_ago)

    seen = []
    real_execute = AsyncSession.execute

    async def execute(self, statement, *args, **kwargs):
        seen.append(statement)
        return await real_execute(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", execute):
        recovered = await recover(long_ago + timedelta(days=1), limit=1)

    assert recovered == [silent]
    locking = [
        str(stmt.compile(compile_kwargs={"literal_binds": True}))
        for stmt in seen
        if getattr(stmt, "_for_update_arg", None) is not None
    ]
    assert len(locking) == 1 and f"IN ({silent})" in locking[0]


@pytest.mark.asyncio
async def test_recovery_skips_callback_writer_and_rechecks_committed_state(
    finished_campaign, sessions
):
    s = finished_campaign
    await make_stale(sessions, s.run.id)
    cutoff = datetime.now(UTC) - timedelta(minutes=20)
    async with sessions() as callback_session:
        await callback_session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == s.run.id)
            .values(logs={"telephony_status_callbacks": [{"status": "answered"}]})
        )
        assert s.run.id not in await recover(cutoff)
        await callback_session.commit()
    assert s.run.id not in await recover(cutoff)


@pytest.mark.asyncio
async def test_monitor_fails_a_silent_call_and_completes_its_campaign(
    finished_campaign, sessions
):
    """The capacity slot is not touched: it stops counting after the same timeout
    (see test_org_count_spans_workers_excludes_other_orgs_and_stale_slots)."""
    s = finished_campaign
    await make_stale(sessions, s.run.id, uncertain=False)
    monitor = CampaignOrchestrator(AsyncMock())
    monitor.publisher.publish_campaign_completed = AsyncMock()

    await monitor._check_stale_campaigns()

    completed = [
        call.kwargs["campaign_id"]
        for call in monitor.publisher.publish_campaign_completed.await_args_list
    ]
    assert s.campaign.id in completed
    run = await db_client.get_workflow_run_by_id(s.run.id)
    assert run.is_completed
    assert "no status for this call within 20 minutes" in run.gathered_context["error"]
    event = run.logs["realtime_feedback_events"][-1]
    assert event["type"] == "rtf-pipeline-error"
    assert event["payload"]["error"] == run.gathered_context["error"]


@pytest.mark.asyncio
async def test_dial_end_event_recovers_lost_placement_responses(
    finished_campaign, sessions
):
    from types import SimpleNamespace

    import httpx

    from api.services.telephony.base import CallInitiationUncertainError
    from api.services.telephony.providers.dial import DialClient
    from api.services.telephony.providers.dial.client import DialAPIError
    from api.tests.telephony.test_dial_provider import (
        ACCOUNT_ID,
        CALL_ID,
        _app,
        _credentials,
        _provider,
        _signed_event,
    )

    s = finished_campaign
    provider = _provider()
    config = SimpleNamespace(
        id=55, organization_id=s.org.id, credentials=_credentials()
    )
    await make_stale(
        sessions,
        s.run.id,
        mode="dial",
        gathered_context={},
        initial_context={"provider": "dial", "telephony_configuration_id": config.id},
    )
    from api.services.telephony.outbound_call import OutboundAttempt

    attempt = OutboundAttempt()
    await db_client.update_workflow_run(
        s.run.id, extra={"outbound_attempt_digest": attempt.digest}
    )
    place = AsyncMock(side_effect=DialAPIError("lost response"))
    with (
        patch.object(DialClient, "make_call", place),
        pytest.raises(CallInitiationUncertainError) as exc,
    ):
        await attempt.place(
            provider,
            to_number="+12025550123",
            webhook_url="unused",
            workflow_run_id=s.run.id,
        )
    assert place.await_count == 2
    await CampaignCallDispatcher()._finish_interrupted_dispatch(
        s.rows[0],
        s.campaign,
        s.run,
        SimpleNamespace(slot_id="slot", scope_key="campaign"),
        exc.value,
        uncertain=True,
        attempted=True,
    )
    assert not await db_client.bind_verified_outbound_call(
        s.run.id,
        organization_id=s.org.id,
        provider="dial",
        config_id=config.id,
        attempt_id="other",
        call_id=CALL_ID,
    )
    assert not await db_client.bind_verified_outbound_call(
        s.run.id,
        organization_id=s.org.id + 1,
        provider="dial",
        config_id=config.id,
        attempt_id=attempt.token,
        call_id=CALL_ID,
    )
    body, headers = _signed_event(
        {
            "type": "call.ended",
            "data": {"callId": CALL_ID, "direction": "outbound", "status": "completed"},
        }
    )
    with (
        patch(
            "api.services.telephony.providers.dial.routes._configs_for_account",
            AsyncMock(return_value=[config]),
        ),
        patch.object(
            DialClient,
            "get_call",
            AsyncMock(
                return_value={
                    "instruction": place.await_args.args[0]["outboundInstruction"]
                }
            ),
        ),
        patch(
            "api.services.telephony.providers.dial.routes.get_telephony_provider_for_run",
            AsyncMock(return_value=provider),
        ),
        patch(
            "api.services.telephony.status_processor.campaign_call_dispatcher.release_call_slot",
            new_callable=AsyncMock,
        ) as release,
        patch(
            "api.services.telephony.status_processor.notify_campaign_call_completed",
            new_callable=AsyncMock,
        ),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app()), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/api/v1/telephony/dial/events/{ACCOUNT_ID}",
                content=body,
                headers=headers,
            )
    assert response.json() == {"status": "success"}
    release.assert_awaited_once_with(s.run.id)
    recovered = await db_client.get_telephony_webhook_run("dial", call_id=CALL_ID)
    assert recovered.id == s.run.id and recovered.is_completed
    assert "call_recovery_token" not in recovered.gathered_context


@pytest.mark.asyncio
async def test_interactive_uncertain_sweep_yields_to_webhook_binding(
    finished_campaign, sessions
):
    from api.tasks.voice_recovery import _recover

    s = finished_campaign
    run_ids = []
    deadline = datetime.now(UTC) - timedelta(minutes=5)
    try:
        async with sessions() as session:
            for token in ["old-a", "old-b"]:
                row = WorkflowRunModel(
                    workflow_id=s.campaign.workflow_id,
                    name="test call",
                    voice_recovery_at=deadline,
                    mode="dial",
                    state="initialized",
                    initial_context={"telephony_configuration_id": 55},
                    gathered_context={
                        "call_recovery_token": token,
                        "call_initiation_uncertain": True,
                    },
                    logs={
                        "outbound_uncertain_at": (
                            datetime.now(UTC) - timedelta(hours=1)
                        ).isoformat()
                    },
                )
                session.add(row)
                await session.flush()
                run_ids.append(row.id)
            await session.commit()
        expired, answered = run_ids
        candidates = await db_client.due_voice_runs()
        assert (expired, s.org.id, deadline) in candidates
        assert (answered, s.org.id, deadline) in candidates
        assert await db_client.bind_verified_outbound_call(
            answered,
            organization_id=s.org.id,
            provider="dial",
            config_id=55,
            attempt_id="old-b",
            call_id="confirmed",
        )
        with (
            patch(
                "api.tasks.voice_recovery.rate_limiter.has_workflow_slot",
                AsyncMock(return_value=False),
            ),
            patch(
                "api.tasks.voice_recovery.get_telephony_provider_for_run",
                new_callable=AsyncMock,
            ) as resolve_provider,
            patch(
                "api.services.call_concurrency.call_concurrency.unregister_active_call",
                new_callable=AsyncMock,
            ) as release,
            patch("api.tasks.arq.enqueue_job", new_callable=AsyncMock),
        ):
            await _recover(expired, s.org.id, deadline)
            await _recover(answered, s.org.id, deadline)
        resolve_provider.assert_not_awaited()
        release.assert_awaited_once_with(expired)
        assert (await db_client.get_workflow_run_by_id(expired)).is_completed
        assert not (await db_client.get_workflow_run_by_id(answered)).is_completed
    finally:
        from sqlalchemy import delete

        async with sessions() as session:
            await session.execute(
                delete(WorkflowRunModel).where(WorkflowRunModel.id.in_(run_ids))
            )
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_run_has_nul", [False, True])
async def test_nul_in_run_logs_does_not_break_recovery(
    finished_campaign, sessions, stale_run_has_nul
):
    """Prod 2026-12-17: one text-chat reply with a NUL stalled the US monitor.

    Postgres keeps ``\\u0000`` in a ``json`` column but every ``->`` on that
    row then fails, and the scan used to read every run's logs. It now reads
    no JSON in SQL, so a stale run saved with a NUL before the serializer
    existed is recovered like any other.
    """
    s = finished_campaign
    # The fixture's engine serializes JSON like prod did: NUL becomes \u0000.
    await make_stale(
        sessions,
        s.run.id,
        **({"logs": {"note": "_\x00"}} if stale_run_has_nul else {}),
    )
    chat = WorkflowRunModel(
        name="chat",
        workflow_id=s.campaign.workflow_id,
        mode="textchat",
        state="completed",
        is_completed=True,
        logs={"realtime_feedback_events": [{"payload": {"text": "_\x00"}}]},
    )
    async with sessions() as session:
        session.add(chat)
        await session.commit()
    try:
        assert s.run.id in await recover()
    finally:
        async with sessions() as session:
            await session.execute(
                delete(WorkflowRunModel).where(WorkflowRunModel.id == chat.id)
            )
            await session.commit()


@pytest.mark.asyncio
async def test_failed_dispatch_recovery_still_completes_campaigns(
    finished_campaign, sessions
):
    s = finished_campaign
    monitor = CampaignOrchestrator(AsyncMock())
    monitor.publisher.publish_campaign_completed = AsyncMock()
    with patch(
        "api.services.campaign.campaign_orchestrator.campaign_call_dispatcher"
    ) as dispatcher:
        dispatcher.recover_stale_dispatches = AsyncMock(
            side_effect=RuntimeError("bad row")
        )
        await monitor._check_stale_campaigns()
        dispatcher.recover_stale_dispatches.assert_awaited_once_with()
    completed = [
        c.kwargs["campaign_id"]
        for c in monitor.publisher.publish_campaign_completed.await_args_list
    ]
    assert s.campaign.id in completed
