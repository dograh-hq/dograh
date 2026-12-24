"""Reconcile abandoned voice attempts without replaying old calls."""

import asyncio
from datetime import datetime

from loguru import logger

from api.db import db_client
from api.enums import CallType, TelephonyCallStatus, WorkflowRunMode, WorkflowRunState
from api.services.call_concurrency import call_concurrency
from api.services.call_concurrency.rate_limiter import rate_limiter
from api.services.campaign.campaign_event_publisher import (
    notify_campaign_call_completed,
)
from api.services.campaign.campaign_retry import plan_campaign_retry
from api.services.telephony.factory import get_telephony_provider_for_run
from api.services.workflow_run_failure import mark_workflow_run_failed


async def _recover(run_id: int, organization_id: int, deadline: datetime) -> bool:
    run = await db_client.get_workflow_run(run_id, organization_id=organization_id)
    if not run or run.is_completed or run.voice_recovery_at != deadline:
        return True
    if await rate_limiter.has_workflow_slot(run_id):
        return False

    terminated = (run.logs or {}).get("provider_terminated") is True
    if run.campaign_id and not terminated:
        return False
    context = run.gathered_context or {}
    call_id = context.get("call_id")
    # Unconfirmed placements use the slot timeout. A worker lost before
    # recording the outcome has the longer, original startup deadline. In
    # both cases the claim rechecks state, deadline and binding under lock.
    uncertain = context.get("call_initiation_uncertain") is True
    unbound_start = (
        run.campaign_id is None
        and run.call_type == CallType.OUTBOUND.value
        and run.state == WorkflowRunState.INITIALIZED.value
        and call_id is None
        and ((run.initial_context or {}).get("direction") == "outbound" or uncertain)
        and (run.initial_context or {}).get("telephony_configuration_id")
    )
    if run.mode == WorkflowRunMode.SMALLWEBRTC.value:
        if run.state == WorkflowRunState.INITIALIZED.value:
            # No offer ever reached the pipeline. No call webhook or charge.
            return await db_client.close_unstarted_session(
                run_id, organization_id, expected_deadline=deadline
            )
    elif not terminated and not unbound_start:
        # Never guess a credential or send an unbound id to the provider.
        if (
            not isinstance(call_id, str)
            or not call_id
            or not (run.initial_context or {}).get("telephony_configuration_id")
        ):
            return False
        # Provider clients place call IDs in a single URL path segment.
        if call_id in (".", "..") or any(c in call_id for c in "/?#\\"):
            return False
        provider = await get_telephony_provider_for_run(run, organization_id)
        if provider.PROVIDER_NAME != run.mode or not await provider.call_has_ended(
            call_id
        ):
            return False

    terminal_call = (run.logs or {}).get("terminal_call")
    provider_status = None
    campaign_retry = None
    if terminated and terminal_call:
        # Import here because the callback module also enqueues ARQ jobs.
        from api.services.telephony.status_processor import (
            RETRYABLE_NOT_CONNECTED_STATUSES,
            TERMINAL_NOT_CONNECTED_STATUSES,
        )

        status = TelephonyCallStatus.from_raw(terminal_call.get("status"))
        if status in TERMINAL_NOT_CONNECTED_STATUSES or (
            status == TelephonyCallStatus.COMPLETED
            and run.state == WorkflowRunState.INITIALIZED.value
        ):
            provider_status = status
        if run.campaign_id and status in RETRYABLE_NOT_CONNECTED_STATUSES:
            # Only read eligibility here. The terminal write must still
            # win its claim before any retry becomes visible.
            campaign_retry = await plan_campaign_retry(
                run, status.value.replace("-", "_"), organization_id=organization_id
            )

    # A stream may have started, renewed or completed during the network call.
    # The deadline and call binding are checked again under the run row lock.
    if await rate_limiter.has_workflow_slot(run_id):
        return False
    closed = await mark_workflow_run_failed(
        run_id,
        "Outbound call startup timed out"
        if unbound_start
        else "The call ended without a final agent result",
        only_if_unfinished=True,
        organization_id=organization_id,
        expected_voice_deadline=deadline,
        expected_call_id=call_id,
        expected_terminal_call=terminal_call,
        provider_status=provider_status,
        campaign_retry=campaign_retry,
        expected_config_id=(run.initial_context or {}).get(
            "telephony_configuration_id"
        ),
    )
    if closed and unbound_start and uncertain:
        await call_concurrency.unregister_active_call(run_id)
    if closed and run.campaign_id:
        await notify_campaign_call_completed(run.campaign_id, run_id)
    return closed


async def sweep_abandoned_voice_runs(_ctx) -> None:
    """Bound concurrent carrier requests. Defer active and uncertain calls."""
    semaphore = asyncio.Semaphore(5)

    async def check(run_id: int, org_id: int, deadline: datetime):
        async with semaphore:
            try:
                async with asyncio.timeout(10):
                    if await _recover(run_id, org_id, deadline):
                        return
            except Exception as exc:
                logger.warning(
                    "Voice recovery deferred for run {} ({})",
                    run_id,
                    type(exc).__name__,
                )
            # Avoid one slow provider permanently occupying the head of the queue.
            await db_client.renew_voice_deadline(run_id, org_id, expected=deadline)

    await asyncio.gather(*(check(*row) for row in await db_client.due_voice_runs()))
