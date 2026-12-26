"""Queue verified Plivo call IDs for settlement through MPS."""

from uuid import UUID

from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.tasks.managed_calls import enqueue_managed_call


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
    await enqueue_managed_call("plivo", organization_id, call_id, workflow_run_id)
