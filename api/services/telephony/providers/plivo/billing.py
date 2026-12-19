"""Queue verified Plivo call IDs for settlement through MPS."""

import asyncio
from uuid import UUID

from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.tasks.function_names import FunctionNames

ENQUEUE_TIMEOUT_SECONDS = 1.0


async def notify_managed_call(provider, organization_id, call_id, workflow_run_id: int):
    if DEPLOYMENT_MODE == "oss" or not provider.is_managed:
        return
    try:
        call_id = str(UUID(call_id))
    except (ValueError, TypeError, AttributeError):
        logger.error(
            "Missing or invalid managed Plivo CallUUID for org {}", organization_id
        )
        return
    from api.tasks.arq import enqueue_job

    try:
        async with asyncio.timeout(ENQUEUE_TIMEOUT_SECONDS):
            await enqueue_job(
                FunctionNames.SETTLE_MANAGED_CALL,
                "plivo",
                organization_id,
                call_id,
                workflow_run_id,
                _job_id=f"managed-call:plivo:{organization_id}:{call_id}",
            )
    except Exception:
        # A queue outage must not prevent call finalization or transfer cleanup.
        logger.exception(
            "Could not queue managed Plivo settlement org={} call={} run={}",
            organization_id,
            call_id,
            workflow_run_id,
        )
