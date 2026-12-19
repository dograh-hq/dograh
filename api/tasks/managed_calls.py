"""Deliver a verified hangup to MPS without blocking Plivo's webhook."""

from arq import Retry
from loguru import logger

from api.services.mps_service_key_client import mps_service_key_client

RETRY_DELAYS = (5, 15, 30, 60)


async def settle_managed_call(
    ctx,
    provider: str,
    organization_id: int,
    call_id: str,
    workflow_run_id: int | None = None,
):
    try:
        await mps_service_key_client.settle_managed_call(
            provider, organization_id, call_id, workflow_run_id
        )
    except Exception as exc:
        attempt = ctx["job_try"]
        if attempt <= len(RETRY_DELAYS):
            raise Retry(defer=RETRY_DELAYS[attempt - 1]) from exc
        logger.error(
            "Managed call settlement exhausted retries for {} org={} call={} run={}",
            provider,
            organization_id,
            call_id,
            workflow_run_id,
        )
        raise
