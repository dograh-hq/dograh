"""Provider-agnostic call status processing.

Extracted from ``api/routes/telephony.py`` so that per-provider route
modules can import the processor and normalized request type without
introducing a circular import on the routes module.
"""

from datetime import UTC, datetime
from typing import Optional

from loguru import logger
from pydantic import BaseModel

from api.constants import AGENT_NOT_STARTED_DISPOSITION
from api.db import db_client
from api.db.workflow_run_client import append_unique_tags
from api.enums import TelephonyCallStatus, WorkflowRunState
from api.services.campaign.campaign_call_dispatcher import campaign_call_dispatcher
from api.services.campaign.campaign_event_publisher import (
    notify_campaign_call_completed,
)
from api.services.campaign.campaign_retry import schedule_campaign_retry
from api.services.workflow.disposition_mapping import map_disposition
from api.tasks.arq import enqueue_job
from api.tasks.function_names import FunctionNames

TERMINAL_NOT_CONNECTED_STATUSES = frozenset(
    {
        TelephonyCallStatus.FAILED,
        TelephonyCallStatus.BUSY,
        TelephonyCallStatus.NO_ANSWER,
        TelephonyCallStatus.CANCELED,
        TelephonyCallStatus.ERROR,
    }
)
IN_FLIGHT_STATUSES = frozenset(
    {
        TelephonyCallStatus.INITIATED,
        TelephonyCallStatus.RINGING,
        TelephonyCallStatus.IN_PROGRESS,
        TelephonyCallStatus.ANSWERED,
    }
)
RETRYABLE_NOT_CONNECTED_STATUSES = frozenset(
    {TelephonyCallStatus.BUSY, TelephonyCallStatus.NO_ANSWER}
)


def _status_value(value: object) -> str:
    status = TelephonyCallStatus.from_raw(value)
    if status is not None:
        return status.value

    return str(value or "").lower()


def _duration_seconds(duration: str | None) -> int | float:
    if duration in (None, ""):
        return 0

    try:
        parsed = float(duration)
    except (TypeError, ValueError):
        return 0

    return int(parsed) if parsed.is_integer() else parsed


async def _enqueue_integrations_for_unconnected_run(
    workflow_run_id: int,
    status: str,
) -> None:
    """Fire post-call integrations (e.g. webhooks) when a call ends before the
    Pipecat pipeline ever starts.

    Enqueues integrations only -- deliberately *not*
    ``PROCESS_WORKFLOW_COMPLETION`` -- so an unconnected call still triggers the
    configured webhooks without incurring platform-usage billing.
    """
    await enqueue_job(FunctionNames.RUN_INTEGRATIONS_POST_WORKFLOW_RUN, workflow_run_id)
    logger.info(
        f"[run {workflow_run_id}] Enqueued post-call integrations after terminal "
        f"telephony status: {status}"
    )


class StatusCallbackRequest(BaseModel):
    """Normalized status callback shape used across all telephony providers.

    Provider-specific route handlers map raw webhook payloads into this shape,
    then hand it off to :func:`_process_status_update`.
    """

    call_id: str
    status: TelephonyCallStatus | str
    from_number: Optional[str] = None
    to_number: Optional[str] = None
    direction: Optional[str] = None
    duration: Optional[str] = None

    extra: dict = {}


async def _process_status_update(workflow_run_id: int, status: StatusCallbackRequest):
    """Process status updates from telephony providers.

    Idempotent: handles repeated callbacks (e.g. from both webhook and CDR).
    """
    normalized_status = TelephonyCallStatus.from_raw(status.status)
    status_value = _status_value(status.status)
    workflow_run = await db_client.get_workflow_run_by_id(workflow_run_id)
    if not workflow_run:
        logger.warning(
            f"[run {workflow_run_id}] Workflow run not found in status update"
        )
        return

    logger.info(
        f"[run {workflow_run_id}] Telephony status update: status={status_value}, "
        f"run_state={workflow_run.state}, duration={status.duration}"
    )

    telephony_callback_logs = workflow_run.logs.get("telephony_status_callbacks", [])
    telephony_callback_log = {
        "status": status_value,
        "timestamp": datetime.now(UTC).isoformat(),
        "call_id": status.call_id,
        "duration": status.duration,
        **status.extra,
    }
    telephony_callback_logs.append(telephony_callback_log)

    logs = {"telephony_status_callbacks": telephony_callback_logs}
    if (
        normalized_status == TelephonyCallStatus.COMPLETED
        or normalized_status in TERMINAL_NOT_CONNECTED_STATUSES
    ):
        # Persist the verified end of the phone leg independently of the
        # pipeline's result. The media worker may have exited without saving it.
        logs["provider_terminated"] = True
        # Keep normalized fields separate from provider extras. A worker may
        # stop before scheduling a retry or saving the final disposition.
        logs["terminal_call"] = {
            "status": normalized_status.value,
            "duration": _duration_seconds(status.duration),
            "call_id": status.call_id,
        }
    await db_client.update_workflow_run(run_id=workflow_run_id, logs=logs)

    if normalized_status == TelephonyCallStatus.COMPLETED:
        logger.info(
            f"[run {workflow_run_id}] Call completed with duration: {status.duration}s"
        )

        await campaign_call_dispatcher.release_call_slot(workflow_run_id)

        # Pipeline finalization owns campaign health accounting. A completed
        # phone call can still have ended because STT/LLM/TTS failed.

        if (
            workflow_run.state == WorkflowRunState.INITIALIZED.value
            and not workflow_run.is_completed
        ):
            # The call connected and ended, but the run never left
            # 'initialized': the media stream did not start, so no agent
            # joined and pipeline finalization will never run for it. Record
            # that outcome here and fire the post-call integrations, or the
            # run ends 'completed' with nothing to tell it from a real call.
            organization_id = workflow_run.workflow.organization_id
            gathered_context = {
                "call_disposition": AGENT_NOT_STARTED_DISPOSITION,
                "mapped_call_disposition": await map_disposition(
                    organization_id, AGENT_NOT_STARTED_DISPOSITION
                ),
                "call_status": normalized_status.value,
            }
            if status.call_id:
                gathered_context["call_id"] = status.call_id

            # The state above is a read from before this callback's own
            # writes, and the stream may have started since. Closing the run
            # is therefore a claim against the pipeline's own
            # initialized -> running claim: whichever takes the row first owns
            # the run's outcome and its integrations, never both.
            closed = await db_client.complete_workflow_run_if_initialized(
                workflow_run_id,
                organization_id,
                gathered_context=gathered_context,
                call_tags=[AGENT_NOT_STARTED_DISPOSITION],
                usage_info={
                    "call_duration_seconds": _duration_seconds(status.duration)
                },
            )
            if closed:
                logger.warning(
                    f"[run {workflow_run_id}] Call completed but the agent never "
                    f"started (run still 'initialized'); marked "
                    f"{AGENT_NOT_STARTED_DISPOSITION}"
                )
                try:
                    await _enqueue_integrations_for_unconnected_run(
                        workflow_run_id, AGENT_NOT_STARTED_DISPOSITION
                    )
                except Exception as e:
                    # The run is already closed, so a retried callback will
                    # not come back here: say loudly that its webhooks are lost.
                    logger.error(
                        f"[run {workflow_run_id}] Could not enqueue post-call "
                        f"integrations for {AGENT_NOT_STARTED_DISPOSITION} run: {e}"
                    )
            else:
                logger.info(
                    f"[run {workflow_run_id}] Run left 'initialized' while its "
                    f"completed callback was being processed; pipeline "
                    f"finalization owns its outcome"
                )
        # Once media has claimed the run, a hangup only ends the phone leg.
        # The pipeline must still commit its result or its setup failure.

    elif normalized_status in TERMINAL_NOT_CONNECTED_STATUSES:
        logger.warning(
            f"[run {workflow_run_id}] Call failed with status: {normalized_status.value}"
        )

        await campaign_call_dispatcher.release_call_slot(workflow_run_id)

        if (
            normalized_status in RETRYABLE_NOT_CONNECTED_STATUSES
            and workflow_run.campaign_id
        ):
            # Persist the retry before making this run terminal. Completion
            # checks must never observe an idle campaign while a retry event
            # is still waiting to create its queue row.
            await schedule_campaign_retry(
                workflow_run,
                normalized_status.value.replace("-", "_"),
                organization_id=workflow_run.workflow.organization_id,
            )

        call_tags = (
            workflow_run.gathered_context.get("call_tags", [])
            if workflow_run.gathered_context
            else []
        )
        call_tags = append_unique_tags(
            call_tags,
            ["not_connected", f"telephony_{normalized_status.value}"],
        )

        gathered_context = {
            "call_tags": call_tags,
            "call_disposition": normalized_status.value,
            "mapped_call_disposition": await map_disposition(
                workflow_run.workflow.organization_id, normalized_status.value
            ),
            # A call that never connected has no conversation to derive an
            # outcome from, so mechanism and disposition are the same value
            # here. Recorded anyway so `call_status` is populated for every
            # run and not just the ones that reached the engine.
            "call_status": normalized_status.value,
        }
        if status.call_id:
            gathered_context["call_id"] = status.call_id

        # Surface the Twilio failure detail so webhooks can tell an invalid
        # number from a temporarily-unavailable one. Twilio puts these on the
        # terminal callback; providers that don't simply omit them.
        sip_code = status.extra.get("SipResponseCode")
        error_code = status.extra.get("ErrorCode")
        if sip_code:
            gathered_context["telephony_sip_code"] = str(sip_code)
        if error_code:
            gathered_context["telephony_error_code"] = str(error_code)

        should_run_post_call_integrations = (
            workflow_run.state == WorkflowRunState.INITIALIZED.value
            and not workflow_run.is_completed
        )

        update_kwargs = {
            "run_id": workflow_run_id,
            "gathered_context": gathered_context,
        }
        if should_run_post_call_integrations:
            # Recheck state under the row lock in case media started while
            # resolving the disposition. A running pipeline owns completion.
            update_kwargs["expected_state"] = WorkflowRunState.INITIALIZED.value
            update_kwargs["is_completed"] = True
            update_kwargs["state"] = WorkflowRunState.COMPLETED.value
            update_kwargs["usage_info"] = {
                "call_duration_seconds": _duration_seconds(status.duration)
            }

        # A startup failure or recovery may have claimed the outcome while
        # this callback was resolving the disposition. Leave its webhook intact.
        updated = await db_client.update_workflow_run(
            **update_kwargs, only_if_unfinished=True
        )

        if updated is not None and should_run_post_call_integrations:
            await _enqueue_integrations_for_unconnected_run(
                workflow_run_id, normalized_status.value
            )
    elif normalized_status in IN_FLIGHT_STATUSES:
        # No-op while the call is in flight.
        pass
    else:
        logger.warning(
            f"[run {workflow_run_id}] Unexpected status update: {status.status}"
        )

    if (
        normalized_status == TelephonyCallStatus.COMPLETED
        or normalized_status in TERMINAL_NOT_CONNECTED_STATUSES
    ):
        await notify_campaign_call_completed(workflow_run.campaign_id, workflow_run_id)
