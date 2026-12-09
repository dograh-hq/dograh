"""Report Pulse's billed minutes to the call's Langfuse trace.

Pulse bills each started minute. The duration comes from Pulse's own call-log
callback, so the quantity matches what Pulse charges. Only the quantity is
sent; the per-minute price lives in the ``pulse`` model definition in Langfuse.
"""

import math

from loguru import logger
from pipecat.utils.run_context import set_current_org_id

from api.db import db_client
from api.services.pipecat.tracing_config import emit_usage_observation
from api.services.workflow.qa.tracing import extract_trace_id

PULSE_MODEL_NAME = "pulse"
PULSE_SPAN_NAME = "pulse-call"
_TRACED_KEY = "pulse_billed_minutes"


def billed_minutes(duration) -> int:
    """Whole started minutes for a Pulse duration in seconds (0 if unknown)."""
    try:
        seconds = float(duration)
    except (TypeError, ValueError):
        return 0
    return math.ceil(seconds / 60) if seconds > 0 else 0


async def trace_pulse_minutes(workflow_run_id: int, duration) -> None:
    """Attach the call's billed Pulse minutes to its Langfuse trace, once."""
    minutes = billed_minutes(duration)
    if minutes <= 0:
        logger.info(f"[Pulse] run {workflow_run_id}: no billable duration to trace")
        return

    workflow_run, organization_id = await db_client.get_workflow_run_with_context(
        workflow_run_id
    )
    if not workflow_run or not organization_id:
        return

    gathered_context = workflow_run.gathered_context or {}
    if gathered_context.get(_TRACED_KEY) is not None:
        return  # already reported for this call

    trace_id = extract_trace_id(gathered_context)
    if not trace_id:
        logger.warning(
            f"[Pulse] run {workflow_run_id}: no Langfuse trace for the call; "
            f"{minutes} billed minute(s) not reported"
        )
        return

    set_current_org_id(organization_id)
    if not emit_usage_observation(
        trace_id,
        PULSE_SPAN_NAME,
        PULSE_MODEL_NAME,
        {"pulse_minutes": minutes},
    ):
        return

    await db_client.update_workflow_run(
        run_id=workflow_run_id, gathered_context={_TRACED_KEY: minutes}
    )
    logger.info(f"[Pulse] run {workflow_run_id}: reported {minutes} billed minute(s)")
