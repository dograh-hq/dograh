"""Deliver a verified hangup to MPS without blocking Plivo's webhook."""

import asyncio

from arq import Retry
from loguru import logger

from api.services.mps_service_key_client import mps_service_key_client
from api.tasks.function_names import FunctionNames

RETRY_DELAYS = (5, 15, 30, 60)
ENQUEUE_RETRY_DELAYS = (1, 5, 15)
# Allow the Redis client to reconnect, but also bound a stalled socket read.
ENQUEUE_ATTEMPT_TIMEOUT = 240
SHUTDOWN_DRAIN_SECONDS = 10
SHUTDOWN_CANCEL_SECONDS = 1

# Retain a strong reference while Redis reconnects. Concurrent callbacks
# for the same leg share the same submission in this API process.
_pending: dict[str, asyncio.Task[None]] = {}


async def _submit(job_id, provider, organization_id, call_id, workflow_run_id):
    from api.tasks.arq import enqueue_job

    for delay in (0, *ENQUEUE_RETRY_DELAYS):
        if delay:
            await asyncio.sleep(delay)
        try:
            async with asyncio.timeout(ENQUEUE_ATTEMPT_TIMEOUT):
                await enqueue_job(
                    FunctionNames.SETTLE_MANAGED_CALL,
                    provider,
                    organization_id,
                    call_id,
                    workflow_run_id,
                    _job_id=job_id,
                )
            return
        except Exception as exc:
            logger.warning(
                "Settlement enqueue failed for {} run={} ({})",
                job_id,
                workflow_run_id,
                type(exc).__name__,
            )
    logger.error(
        "Settlement enqueue exhausted retries for {} run={}", job_id, workflow_run_id
    )


async def enqueue_managed_call(provider, organization_id, call_id, workflow_run_id):
    job_id = f"managed-call:{provider}:{organization_id}:{call_id}"
    if job_id in _pending:
        return
    task = asyncio.create_task(
        _submit(job_id, provider, organization_id, call_id, workflow_run_id),
        name=job_id,
    )
    _pending[job_id] = task
    task.add_done_callback(lambda done: _pending.pop(job_id, None))
    # Let the initial enqueue start without waiting for Redis or cancelling
    # the client's retry budget when the webhook finishes.
    await asyncio.sleep(0)


async def drain_managed_call_enqueues():
    if not _pending:
        return
    _, pending = await asyncio.wait(
        list(_pending.values()), timeout=SHUTDOWN_DRAIN_SECONDS
    )
    for task in pending:
        logger.error("Shutdown interrupted settlement enqueue for {}", task.get_name())
        task.cancel()
    if pending:
        # A Redis operation can take time to unwind cancellation. Never let
        # cleanup consume the budget reserved for event delivery and teardown.
        await asyncio.wait(pending, timeout=SHUTDOWN_CANCEL_SECONDS)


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
