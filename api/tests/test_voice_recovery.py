"""Use real row locks for the race between call completion, media and recovery."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.db.models import WorkflowRunModel
from api.services import workflow_run_failure
from api.services.telephony.providers.exotel.provider import ExotelProvider
from api.services.telephony.providers.twilio.provider import TwilioProvider
from api.tasks import arq, voice_recovery
from api.tasks.function_names import FunctionNames
from api.tests.test_run_model_snapshot_db import snapshot_db as recovery_fixture

recovery_db = recovery_fixture


@pytest.fixture
async def stale(recovery_db, monkeypatch, no_disposition_mapping):
    client, org, run_id = recovery_db
    assert not any(row[0] == run_id for row in await client.due_voice_runs())
    deadline = datetime.now(UTC) - timedelta(minutes=5)
    async with client.async_session() as session:
        run = await session.get(WorkflowRunModel, run_id)
        run.voice_recovery_at = deadline
        run.initial_context = {"telephony_configuration_id": 42}
        run.gathered_context = {"call_id": "verified", "prior": "preserved"}
        run.usage_info = {"call_duration_seconds": 37, "tts": {"voice": 11}}
        run.transcript_url = "transcript.json"
        run.logs = {"realtime_feedback_events": [{"turn": 1}]}
        await session.commit()
    assert (run_id, org, deadline) in await client.due_voice_runs()
    monkeypatch.setattr(workflow_run_failure, "db_client", client)
    monkeypatch.setattr(voice_recovery, "db_client", client)
    provider = SimpleNamespace(
        PROVIDER_NAME="twilio", call_has_ended=AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        voice_recovery,
        "get_telephony_provider_for_run",
        AsyncMock(return_value=provider),
    )
    monkeypatch.setattr(
        voice_recovery.rate_limiter, "has_workflow_slot", AsyncMock(return_value=False)
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(arq, "enqueue_job", enqueue)
    return SimpleNamespace(
        client=client,
        org=org,
        run=run_id,
        deadline=deadline,
        provider=provider,
        enqueue=enqueue,
    )


async def test_two_sweepers_preserve_history_and_notify_once(stale):
    args = (stale.run, stale.org, stale.deadline)
    await asyncio.gather(voice_recovery._recover(*args), voice_recovery._recover(*args))
    run = await stale.client.get_workflow_run(stale.run, organization_id=stale.org)
    assert run.is_completed and run.state == "completed"
    assert run.gathered_context["call_disposition"] == "error"
    assert run.gathered_context["prior"] == "preserved"
    assert run.usage_info == {"call_duration_seconds": 37, "tts": {"voice": 11}}
    assert run.transcript_url == "transcript.json"
    assert run.logs["realtime_feedback_events"][0] == {"turn": 1}
    assert len(run.logs["realtime_feedback_events"]) == 2
    stale.enqueue.assert_awaited_once_with(
        FunctionNames.PROCESS_WORKFLOW_COMPLETION, stale.run
    )


@pytest.mark.parametrize(
    "winner",
    ["media", "callback", "rebound", "slot", "active", "redis_down", "provider_down"],
)
async def test_recovery_defers_when_ownership_or_provider_is_uncertain(
    stale, winner, monkeypatch
):
    async def during_poll(_call_id):
        if winner == "media":
            assert await stale.client.mark_workflow_run_running(stale.run, stale.org)
        elif winner == "callback":
            await stale.client.update_workflow_run(
                stale.run,
                is_completed=True,
                state="completed",
                gathered_context={"call_disposition": "completed"},
            )
        elif winner == "rebound":
            await stale.client.update_workflow_run(
                stale.run, gathered_context={"call_id": "other"}
            )
        elif winner == "provider_down":
            raise TimeoutError()
        return winner != "active"

    if winner == "redis_down":
        voice_recovery.rate_limiter.has_workflow_slot.side_effect = ConnectionError()
    if winner == "slot":
        voice_recovery.rate_limiter.has_workflow_slot.return_value = True
    stale.provider.call_has_ended.side_effect = during_poll
    monkeypatch.setattr(
        stale.client,
        "due_voice_runs",
        AsyncMock(return_value=[(stale.run, stale.org, stale.deadline)]),
    )
    await voice_recovery.sweep_abandoned_voice_runs({})
    run = await stale.client.get_workflow_run(stale.run, organization_id=stale.org)
    assert run.is_completed == (winner == "callback")
    assert "error" not in run.gathered_context
    if winner != "callback":
        assert run.voice_recovery_at > stale.deadline
    stale.enqueue.assert_not_awaited()


async def test_expired_browser_session_does_not_send_a_failure_webhook(stale):
    async with stale.client.async_session() as session:
        run = await session.get(WorkflowRunModel, stale.run)
        run.mode = "smallwebrtc"
        run.gathered_context = {}
        await session.commit()
    assert await voice_recovery._recover(stale.run, stale.org, stale.deadline)
    assert not await stale.client.mark_workflow_run_running(stale.run, stale.org)
    stale.enqueue.assert_not_awaited()
    stale.provider.call_has_ended.assert_not_awaited()


async def test_lost_enqueue_is_recovered_without_billing_or_extraction(
    stale, monkeypatch
):
    from api.tasks import workflow_completion

    stale.enqueue.side_effect = ConnectionError("queue unavailable")
    assert await voice_recovery._recover(stale.run, stale.org, stale.deadline)
    async with stale.client.async_session() as session:
        run = await session.get(WorkflowRunModel, stale.run)
        completion = run.extra["workflow_completion"]
        assert completion["integrations_only"] and completion["status"] == "pending"
        run.extra = {"workflow_completion": {**completion, "created_at": 1}}
        await session.commit()
    assert stale.run in await stale.client.get_overdue_workflow_completions()
    monkeypatch.setattr(workflow_completion, "db_client", stale.client)
    register = AsyncMock()
    monkeypatch.setattr(stale.client, "add_call_disposition_code", register)
    for method in (
        "run_integrations_post_workflow_run",
        "run_final_extraction",
        "report_completed_workflow_run_platform_usage",
        "sync_external_pbx_call_record",
    ):
        monkeypatch.setattr(workflow_completion, method, AsyncMock())
    await workflow_completion.process_workflow_completion({}, stale.run)
    await workflow_completion.process_workflow_completion({}, stale.run)
    workflow_completion.run_integrations_post_workflow_run.assert_awaited_once_with(
        {}, stale.run
    )
    register.assert_awaited_once_with(
        run.workflow_id, run.gathered_context["mapped_call_disposition"]
    )
    workflow_completion.run_final_extraction.assert_not_awaited()
    workflow_completion.report_completed_workflow_run_platform_usage.assert_not_awaited()
    workflow_completion.sync_external_pbx_call_record.assert_not_awaited()
    assert stale.run not in await stale.client.get_overdue_workflow_completions()


async def test_running_browser_with_expired_worker_lease_notifies_once(stale):
    async with stale.client.async_session() as session:
        run = await session.get(WorkflowRunModel, stale.run)
        run.mode = "smallwebrtc"
        run.state = "running"
        run.gathered_context = {}
        await session.commit()
    assert await voice_recovery._recover(stale.run, stale.org, stale.deadline)
    stale.enqueue.assert_awaited_once_with(
        FunctionNames.PROCESS_WORKFLOW_COMPLETION, stale.run
    )
    stale.provider.call_has_ended.assert_not_awaited()


async def test_worker_heartbeat_invalidates_sweeper_snapshot(stale):
    async with stale.client.async_session() as session:
        run = await session.get(WorkflowRunModel, stale.run)
        run.state = "running"
        await session.commit()
    await stale.client.renew_voice_deadline(stale.run, stale.org)
    await voice_recovery._recover(stale.run, stale.org, stale.deadline)
    stale.provider.call_has_ended.assert_not_awaited()
    stale.enqueue.assert_not_awaited()
    run = await stale.client.get_workflow_run(stale.run, organization_id=stale.org)
    assert not run.is_completed


@pytest.mark.parametrize(
    "provider, payload, ended",
    [
        (ExotelProvider, {"Call": {"Status": "completed"}}, True),
        (ExotelProvider, {"Status": "BUSY"}, True),
        (ExotelProvider, {"Status": "in-progress"}, False),
        (TwilioProvider, {"status": "error"}, True),
        (TwilioProvider, {}, False),
    ],
)
async def test_recovery_uses_terminal_carrier_status(provider, payload, ended):
    carrier = provider({})
    carrier.get_call_status = AsyncMock(return_value=payload)
    assert await carrier.call_has_ended("verified") is ended


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_hangup_during_setup_keeps_failure_notification(
    stale, monkeypatch, status
):
    from api.services.pipecat.run_pipeline import _guard_voice_pipeline
    from api.services.telephony import status_processor

    monkeypatch.setattr(status_processor, "db_client", stale.client)
    monkeypatch.setattr(
        status_processor.campaign_call_dispatcher, "release_call_slot", AsyncMock()
    )
    monkeypatch.setattr(status_processor, "notify_campaign_call_completed", AsyncMock())
    monkeypatch.setattr(status_processor, "enqueue_job", stale.enqueue)
    assert await stale.client.mark_workflow_run_running(stale.run, stale.org)
    with pytest.raises(RuntimeError, match="transport failed"):
        async with _guard_voice_pipeline(stale.run, stale.org, True):
            await status_processor._process_status_update(
                stale.run,
                status_processor.StatusCallbackRequest(
                    call_id="verified", status=status
                ),
            )
            raise RuntimeError("transport failed")
    run = await stale.client.get_workflow_run(stale.run, organization_id=stale.org)
    assert run.is_completed and run.extra["workflow_completion"]["integrations_only"]
    stale.enqueue.assert_awaited_once_with(
        FunctionNames.PROCESS_WORKFLOW_COMPLETION, stale.run
    )


@pytest.mark.parametrize("case", ["abandoned", "inbound", "uncertain", "claimed"])
async def test_no_carrier_id_expires_only_unclaimed_interactive_dials(stale, case):
    async with stale.client.async_session() as session:
        run = await session.get(WorkflowRunModel, stale.run)
        run.call_type = "inbound" if case == "inbound" else "outbound"
        run.state = "running" if case == "claimed" else "initialized"
        run.initial_context = {
            "telephony_configuration_id": 42,
            "direction": run.call_type,
        }
        run.gathered_context = {"call_initiation_uncertain": case == "uncertain"}
        await session.commit()

    await voice_recovery._recover(stale.run, stale.org, stale.deadline)
    run = await stale.client.get_workflow_run(stale.run, organization_id=stale.org)
    expected = case in {"abandoned", "uncertain"}
    assert run.is_completed == expected
    assert stale.enqueue.await_count == int(expected)
    stale.provider.call_has_ended.assert_not_awaited()


@pytest.mark.parametrize(
    "outcome", ["callback", "timeout", "live_slot", "destination_changed"]
)
async def test_uncertain_attempt_claim_is_scoped_and_atomic(
    stale, monkeypatch, outcome
):
    from api.services.telephony.outbound_call import OutboundAttempt

    attempts = (OutboundAttempt(), OutboundAttempt())
    scope = dict(provider="twilio", config_id=42, organization_id=stale.org)
    async with stale.client.async_session() as session:
        run = await session.get(WorkflowRunModel, stale.run)
        run.gathered_context = {}
        run.voice_recovery_at = None
        await session.commit()

    winners = await asyncio.gather(
        *(
            stale.client.reserve_outbound_attempt(
                stale.run,
                **scope,
                attempt_digest=a.digest,
                called_number="+15551234567",
            )
            for a in attempts
        )
    )
    assert sum(winners) == 1
    attempt = attempts[winners.index(True)]
    assert await stale.client.record_uncertain_outbound_call(
        stale.run,
        **scope,
        attempt_digest=attempt.digest,
        error="timeout",
        started_at=stale.deadline - timedelta(minutes=20),
        deadline=stale.deadline,
    )
    assert (stale.run, stale.org, stale.deadline) in await stale.client.due_voice_runs()

    async def bind(**overrides):
        params = {
            **scope,
            "attempt_id": attempt.token,
            "call_id": "verified",
            **overrides,
        }
        return await stale.client.bind_verified_outbound_call(stale.run, **params)

    assert not await bind(provider="another")
    assert not await bind(organization_id=stale.org + 1)
    assert not await bind(config_id=43)
    assert not await bind(attempt_id="wrong")
    if outcome == "destination_changed":
        from fastapi import HTTPException

        from api.services.telephony import webhooks

        monkeypatch.setattr(webhooks, "db_client", stale.client)
        pending = await stale.client.get_telephony_webhook_run(
            "twilio", run_id=stale.run, organization_id=stale.org
        )

        async def lookup(call_id):
            # Change the stored destination while the carrier read is in flight.
            async with stale.client.async_session() as session:
                row = await session.get(WorkflowRunModel, stale.run)
                row.initial_context = {
                    **row.initial_context,
                    "called_number": "+15551234568",
                }
                await session.commit()
            return {"sid": call_id, "to": "+15551234567", "status": "completed"}

        provider = TwilioProvider({})
        monkeypatch.setattr(provider, "get_call_status", lookup)
        with pytest.raises(HTTPException) as exc:
            await webhooks.WebhookRun(pending, provider).verify_status(
                SimpleNamespace(query_params={"attempt_token": attempt.token}),
                {"call_id": "verified", "status": "completed"},
            )
        assert exc.value.status_code == 503
        current = await stale.client.get_workflow_run(
            stale.run, organization_id=stale.org
        )
        assert current.gathered_context["call_initiation_uncertain"]
        assert "call_id" not in current.gathered_context
        return
    release = AsyncMock()
    monkeypatch.setattr(
        voice_recovery.call_concurrency, "unregister_active_call", release
    )
    if outcome == "callback":
        # The callback wins between the sweep's read and terminal write.
        fail = voice_recovery.mark_workflow_run_failed

        async def raced(*args, **kwargs):
            assert await bind()
            return await fail(*args, **kwargs)

        monkeypatch.setattr(voice_recovery, "mark_workflow_run_failed", raced)
    elif outcome == "live_slot":
        voice_recovery.rate_limiter.has_workflow_slot.return_value = True

    args = stale.run, stale.org, stale.deadline
    if outcome == "callback":
        await voice_recovery._recover(*args)
    else:
        await asyncio.gather(
            voice_recovery._recover(*args), voice_recovery._recover(*args)
        )
    run = await stale.client.get_workflow_run(stale.run, organization_id=stale.org)
    assert run.is_completed == (outcome == "timeout")
    assert release.await_count == stale.enqueue.await_count == int(outcome == "timeout")
    if outcome == "callback":
        assert run.gathered_context["call_id"] == "verified"
        assert run.voice_recovery_at > stale.deadline
    if outcome != "live_slot":
        assert not await bind(call_id="replacement")
    stale.provider.call_has_ended.assert_not_awaited()


@pytest.mark.parametrize(
    "initial, allowed",
    [
        ({}, True),
        ({"telephony_configuration_id": 43}, False),
        ({"provider": "other"}, False),
        ({"direction": "inbound"}, False),
    ],
)
@pytest.mark.parametrize("provider", ["twilio", "ari"])
async def test_first_placement_can_pin_configuration_only_on_fresh_runs(
    stale, initial, allowed, provider
):
    from api.services.telephony.outbound_call import OutboundAttempt

    async with stale.client.async_session() as session:
        run = await session.get(WorkflowRunModel, stale.run)
        run.initial_context = initial
        run.mode = provider
        run.gathered_context = {}
        await session.commit()
    assert (
        await stale.client.reserve_outbound_attempt(
            stale.run,
            provider=provider,
            config_id=42,
            organization_id=stale.org,
            attempt_digest=OutboundAttempt().digest,
            called_number="+15551234567",
        )
        == allowed
    )
    run = await stale.client.get_workflow_run(stale.run, organization_id=stale.org)
    if allowed:
        assert run.initial_context == {
            "telephony_configuration_id": 42,
            "called_number": "+15551234567",
            "provider": provider,
            "direction": "outbound",
        }
    else:
        assert run.initial_context == initial
