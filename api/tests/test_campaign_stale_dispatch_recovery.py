"""Durable recovery of uncertain calls that never receive a provider callback."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import update

from api.db import db_client
from api.db.models import QueuedRunModel, WorkflowRunModel
from api.services.call_concurrency.rate_limiter import FLEET_CONCURRENT_KEY, RateLimiter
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


async def make_uncertain(sessions, run_id, *, logs=None, **values):
    old = datetime.now(UTC) - timedelta(minutes=21)
    async with sessions() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == run_id)
            .values(
                {
                    "state": "initialized",
                    "is_completed": False,
                    "created_at": old,
                    "gathered_context": {
                        "call_initiation_uncertain": True,
                        "error": "provider request timed out",
                        "call_tags": ["retry"],
                    },
                    "logs": logs
                    if logs is not None
                    else {"campaign_dispatch": {"uncertain_at": old.isoformat()}},
                    **values,
                }
            )
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_stale_dispatch_becomes_terminal_and_cleanup_is_durable(
    finished_campaign, sessions, legacy
):
    s = finished_campaign
    await make_uncertain(sessions, s.run.id, logs={} if legacy else None)
    await db_client.update_queued_run(s.rows[0].id, state="processing")
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id) is None

    cutoff = datetime.now(UTC) - timedelta(minutes=20)
    pending = await db_client.recover_stale_campaign_dispatches(stale_before=cutoff)
    assert [row["workflow_run_id"] for row in pending] == [s.run.id]
    async with sessions() as session:
        run = await session.get(WorkflowRunModel, s.run.id)
        row = await session.get(QueuedRunModel, s.rows[0].id)
    assert (run.state, run.is_completed, row.state) == ("completed", True, "failed")
    assert run.gathered_context["error"] == "provider request timed out"
    assert run.gathered_context["call_tags"] == ["retry"]
    assert run.gathered_context["call_status"] == "failed"
    assert run.logs["campaign_dispatch"]["outcome"] == "stale"
    assert await db_client.complete_campaign_if_idle(s.campaign.id, s.org.id)

    # Cleanup is discoverable even after campaign completion and a new process.
    assert (
        await db_client.recover_stale_campaign_dispatches(stale_before=cutoff)
        == pending
    )
    await db_client.mark_campaign_dispatch_slot_reconciled(s.run.id, s.org.id + 1000000)
    assert (
        await db_client.recover_stale_campaign_dispatches(stale_before=cutoff)
        == pending
    )
    await db_client.mark_campaign_dispatch_slot_reconciled(s.run.id, s.org.id)
    assert await db_client.recover_stale_campaign_dispatches(stale_before=cutoff) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "fresh",
        "boundary",
        "legacy_fresh",
        "running",
        "terminal",
        "callback",
        "ordinary",
    ],
)
async def test_recovery_preserves_recent_and_provider_observed_calls(
    finished_campaign, sessions, case
):
    s = finished_campaign
    cutoff = datetime.now(UTC) - timedelta(minutes=20)
    values = {}
    if case in ("fresh", "boundary"):
        values["logs"] = {
            "campaign_dispatch": {
                "uncertain_at": (
                    datetime.now(UTC)
                    if case == "fresh"
                    else cutoff + timedelta(microseconds=1)
                ).isoformat()
            }
        }
    elif case == "legacy_fresh":
        values["logs"] = {}
        await db_client.update_queued_run(s.rows[0].id, processed_at=datetime.now(UTC))
    elif case == "running":
        values["state"] = "running"
    elif case == "terminal":
        values.update(state="completed", is_completed=True)
    elif case == "callback":
        values["logs"] = {"telephony_status_callbacks": [{"status": "ringing"}]}
    else:
        values["gathered_context"] = {}
    await make_uncertain(sessions, s.run.id, **values)
    assert await db_client.recover_stale_campaign_dispatches(stale_before=cutoff) == []


@pytest.mark.asyncio
async def test_recovery_skips_callback_writer_and_rechecks_committed_state(
    finished_campaign, sessions
):
    s = finished_campaign
    await make_uncertain(sessions, s.run.id)
    cutoff = datetime.now(UTC) - timedelta(minutes=20)
    async with sessions() as callback_session:
        await callback_session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == s.run.id)
            .values(logs={"telephony_status_callbacks": [{"status": "answered"}]})
        )
        assert (
            await db_client.recover_stale_campaign_dispatches(stale_before=cutoff) == []
        )
        await callback_session.commit()
    assert await db_client.recover_stale_campaign_dispatches(stale_before=cutoff) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mapping_expired", [False, True])
async def test_monitor_recovers_without_callback_and_retries_redis_cleanup(
    finished_campaign, sessions, mapping_expired
):
    s = finished_campaign
    limiter = RateLimiter()
    redis = await limiter._get_redis()
    scope = f"campaign:{s.campaign.id}"
    slot = await limiter.try_acquire_concurrent_slot_details(
        s.org.id, 10, scope_key=scope, scope_max_concurrent=10
    )
    other_slot = await limiter.try_acquire_concurrent_slot_details(s.org.id, 10)
    mapping_key = f"workflow_slot_mapping:{s.run.id}"
    try:
        await limiter.store_workflow_slot_mapping_if_absent(
            s.run.id, s.org.id, slot.slot_id, scope_key=scope
        )
        if mapping_expired:
            await redis.expire(mapping_key, -1)
        await make_uncertain(
            sessions,
            s.run.id,
            logs={
                "campaign_dispatch": {
                    "uncertain_at": (
                        datetime.now(UTC) - timedelta(minutes=21)
                    ).isoformat(),
                    "slot_id": slot.slot_id,
                    "scope_key": scope,
                }
            },
        )
        with patch(
            "api.services.campaign.campaign_call_dispatcher.rate_limiter", limiter
        ):
            monitor = CampaignOrchestrator(AsyncMock())
            monitor.publisher.publish_campaign_completed = AsyncMock()
            with patch.object(
                limiter, "release_concurrent_slot", AsyncMock(return_value=None)
            ):
                await monitor._check_stale_campaigns()
            monitor.publisher.publish_campaign_completed.assert_awaited_once()
            assert (
                await redis.zscore(f"concurrent_calls:{scope}", slot.slot_id)
                is not None
            )
            async with sessions() as session:
                run = await session.get(WorkflowRunModel, s.run.id)
                assert run.logs["campaign_dispatch"]["slot_cleanup_pending"]

            # Fresh instances find cleanup for the now-completed campaign.
            await CampaignOrchestrator(AsyncMock())._check_stale_campaigns()
            await CampaignCallDispatcher().recover_stale_dispatches()
        assert not await redis.exists(mapping_key)
        assert await redis.zscore(f"concurrent_calls:{s.org.id}", slot.slot_id) is None
        assert await redis.zscore(f"concurrent_calls:{scope}", slot.slot_id) is None
        assert (
            await redis.zscore(FLEET_CONCURRENT_KEY, f"{s.org.id}:{slot.slot_id}")
            is None
        )
        assert (
            await redis.zscore(f"concurrent_calls:{s.org.id}", other_slot.slot_id)
            is not None
        )
        async with sessions() as session:
            run = await session.get(WorkflowRunModel, s.run.id)
            assert run.logs["campaign_dispatch"]["slot_cleanup_pending"] is False
    finally:
        await limiter.release_concurrent_slot(s.org.id, slot.slot_id, scope_key=scope)
        await limiter.release_concurrent_slot(s.org.id, other_slot.slot_id)
        await redis.delete(mapping_key)
        await limiter.close()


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
    await make_uncertain(
        sessions,
        s.run.id,
        mode="dial",
        gathered_context={},
        initial_context={"provider": "dial", "telephony_configuration_id": config.id},
    )
    place = AsyncMock(side_effect=DialAPIError("lost response"))
    with (
        patch.object(DialClient, "make_call", place),
        pytest.raises(CallInitiationUncertainError) as exc,
    ):
        await provider.initiate_call("+12025550123", "unused", s.run.id)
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
    assert not await db_client.bind_uncertain_dial_call(
        s.run.id, s.org.id, config.id, "other", CALL_ID
    )
    assert not await db_client.bind_uncertain_dial_call(
        s.run.id, s.org.id + 1, config.id, exc.value.recovery_token, CALL_ID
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
    recovered = await db_client.get_workflow_run_by_call_id(CALL_ID)
    assert recovered.id == s.run.id and recovered.is_completed
    assert "call_recovery_token" not in recovered.gathered_context
