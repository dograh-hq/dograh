"""Finalize workflow runs that fail before the call pipeline starts.

Workflow runs are created before quota authorization and call initiation.
When either step fails, the rejection travels back to the telephony provider
or API caller, but nothing reaches the run's owner: the run sits in
``initialized`` state forever with an empty detail page. Writing the error
into ``gathered_context`` makes it available to integrations. A persisted
real-time feedback event makes the failure visible in the run transcript, and
the post-run integration job delivers configured webhooks.
"""

import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from loguru import logger

from api.constants import AGENT_NOT_STARTED_DISPOSITION
from api.db import db_client
from api.enums import TelephonyCallStatus, WorkflowRunState
from api.services.pipecat.realtime_feedback_events import (
    build_pipeline_error_event,
    stamp_realtime_feedback_event,
)
from api.services.workflow.disposition_mapping import map_disposition
from api.tasks.function_names import FunctionNames

if TYPE_CHECKING:
    from api.db.campaign_client import CampaignRetryPlan
    from api.services.telephony.base import CallInitiationUncertainError


async def record_uncertain_outbound_call(
    run_id: int,
    provider_name: str,
    config_id: int,
    error: "CallInitiationUncertainError",
) -> None:
    """Retain the bound slot while waiting for the carrier's terminal callback."""
    await db_client.update_workflow_run(
        run_id=run_id,
        only_if_unfinished=True,
        initial_context={
            "provider": provider_name,
            "telephony_configuration_id": config_id,
        },
        gathered_context={
            "call_initiation_uncertain": True,
            "error": str(error),
            "call_recovery_token": error.recovery_token,
        },
        logs={"outbound_uncertain_at": datetime.now(UTC).isoformat()},
    )


def build_run_failure_event(error_message: str) -> dict:
    """The transcript event that shows why a run ended before its call began."""
    return stamp_realtime_feedback_event(
        build_pipeline_error_event(
            error=error_message,
            fatal=True,
            processor="call_start",
        ),
        timestamp=datetime.now(UTC).isoformat(timespec="milliseconds"),
        turn=0,
    )


async def mark_workflow_run_failed(
    workflow_run_id: int,
    error_message: str,
    *,
    only_if_unfinished: bool = True,
    expected_recovery_token: str | None = None,
    expected_voice_deadline: datetime | None = None,
    expected_call_id: str | None = None,
    expected_config_id: int | None = None,
    expected_terminal_call: dict | None = None,
    provider_status: TelephonyCallStatus | None = None,
    campaign_retry: "CampaignRetryPlan | None" = None,
    organization_id: int | None = None,
) -> bool:
    """Complete the run with a user-visible error and notify integrations.

    Best-effort: callers invoke this while rejecting a call, so a bookkeeping
    failure must never mask the original rejection path.
    """
    # When a callback exited before finishing an unconnected call, deliver
    # the provider's outcome, without fabricating a pipeline error.
    if provider_status is None:
        disposition = TelephonyCallStatus.ERROR.value
        context = {"error": error_message, "call_status": disposition}
        logs = {"realtime_feedback_events": [build_run_failure_event(error_message)]}
    else:
        missed_media = provider_status == TelephonyCallStatus.COMPLETED
        disposition = (
            AGENT_NOT_STARTED_DISPOSITION if missed_media else provider_status.value
        )
        context = {
            "call_status": provider_status.value,
            "call_tags": [disposition]
            if missed_media
            else ["not_connected", f"telephony_{disposition}"],
        }
        if not expected_call_id and (expected_terminal_call or {}).get("call_id"):
            context["call_id"] = expected_terminal_call["call_id"]
        logs = None

    try:
        # Inside the try because this reads the organization's disposition
        # mapping: a failure resolving it must not mask the rejection this
        # function is recording, same as the write below.
        if organization_id is None:
            organization_id = await db_client.get_organization_id_by_workflow_run_id(
                workflow_run_id
            )
        mapped_disposition = await map_disposition(organization_id, disposition)
        updated = await db_client.update_workflow_run(
            only_if_unfinished=only_if_unfinished,
            organization_id=organization_id,
            expected_voice_deadline=expected_voice_deadline,
            expected_call_id=expected_call_id,
            expected_config_id=expected_config_id,
            expected_terminal_call=expected_terminal_call,
            campaign_retry=campaign_retry,
            preserve_run_history=True,
            expected_recovery_token=expected_recovery_token,
            run_id=workflow_run_id,
            is_completed=True,
            state=WorkflowRunState.COMPLETED.value,
            usage_info={
                "call_duration_seconds": (expected_terminal_call or {}).get(
                    "duration", 0
                )
            },
            gathered_context={
                **context,
                "call_disposition": disposition,
                "mapped_call_disposition": mapped_disposition,
            },
            logs=logs,
            # Commit the notification intent with the failure. The existing
            # completion sweep can recover a lost enqueue or a worker crash.
            extra={
                "workflow_completion": {
                    "status": "pending",
                    "created_at": time.time(),
                    "integrations_only": True,
                }
            },
        )
        if updated is None:
            return False
    except Exception as e:  # noqa: BLE001 - bookkeeping must remain best-effort
        logger.error(f"Failed to record failure on workflow run {workflow_run_id}: {e}")
        return False

    try:
        # Imported lazily to avoid loading the ARQ worker/task graph when route
        # modules import this helper.
        from api.tasks.arq import enqueue_job

        await enqueue_job(
            FunctionNames.PROCESS_WORKFLOW_COMPLETION,
            workflow_run_id,
        )
    except Exception as e:  # noqa: BLE001 - notification must not mask rejection
        logger.error(
            f"Failed to enqueue integrations for failed workflow run "
            f"{workflow_run_id}: {e}"
        )
    return True
