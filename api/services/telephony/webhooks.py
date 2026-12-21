"""Bind provider-specific callbacks to their stored workflow run and configuration."""

import asyncio
from typing import NamedTuple

from fastapi import HTTPException
from loguru import logger

from api.db import db_client
from api.db.models import WorkflowRunModel
from api.services.telephony.base import TelephonyProvider
from api.services.telephony.factory import get_telephony_provider_for_run
from pipecat.utils.run_context import set_current_run_id


class WebhookRun(NamedTuple):
    run: WorkflowRunModel
    provider: TelephonyProvider

    def matches_call(self, call_id: str | None) -> bool:
        """For callbacks with a stable call ID, require a stored binding."""
        stored = (self.run.gathered_context or {}).get("call_id")
        return isinstance(call_id, str) and bool(call_id) and call_id == stored

    async def verify_call(
        self, call_id: str | None, request_id: str | None = None
    ) -> bool:
        """After signature verification, wait for the outbound worker's binding.

        The dialing response is authoritative. Never let a callback choose an
        unbound run's call ID. A slow response gets a retryable failure.
        """
        if not isinstance(call_id, str) or not call_id:
            return False
        run = self.run
        for delay in (0.05, 0.1, 0.2, 0.4, 0.8):
            if (run.gathered_context or {}).get("call_id"):
                break
            if run.is_completed:
                return False
            await asyncio.sleep(delay)
            run = await db_client.get_telephony_webhook_run(
                self.run.mode,
                run_id=self.run.id,
                workflow_id=self.run.workflow_id,
                organization_id=self.run.workflow.organization_id,
            )
            if not run or (run.initial_context or {}).get(
                "telephony_configuration_id"
            ) != (self.run.initial_context or {}).get("telephony_configuration_id"):
                return False
        context = run.gathered_context or {}
        bound = context.get("call_id")
        if not bound:
            raise HTTPException(
                503, "Call binding pending", headers={"Retry-After": "1"}
            )
        if bound == call_id:
            return True
        if (
            run.mode not in {"plivo", "vobiz"}
            or context.get(f"{run.mode}_request_uuid") != bound
        ):
            return False
        if request_id != bound and not (run.mode == "plivo" and request_id is None):
            return False
        return await db_client.promote_telephony_call(
            run_id=run.id,
            organization_id=run.workflow.organization_id,
            provider=run.mode,
            request_id=bound,
            call_id=call_id,
        )


async def resolve_webhook_run(
    expected_provider: str,
    *,
    run_id: int | None = None,
    call_id: str | None = None,
    workflow_id: int | None = None,
    organization_id: int | None = None,
) -> WebhookRun | None:
    """The route chooses the provider. Request fields can only narrow the lookup.

    The run's mode is authoritative, including on legacy runs whose configuration
    falls back to the organization's current default. Check that configuration
    separately before using its verifier, parser or call controls.
    """
    run = await db_client.get_telephony_webhook_run(
        expected_provider,
        run_id=run_id,
        call_id=call_id,
        workflow_id=workflow_id,
        organization_id=organization_id,
    )
    if not run or run.mode != expected_provider:
        return None
    context = run.initial_context or {}
    if context.get("provider", expected_provider) != expected_provider:
        return None
    try:
        provider = await get_telephony_provider_for_run(
            run, run.workflow.organization_id
        )
    except ValueError:
        logger.warning(
            f"[run {run.id}] No active configuration for {expected_provider} callback"
        )
        return None
    if provider.PROVIDER_NAME != expected_provider:
        logger.warning(
            f"[run {run.id}] Configuration does not match {expected_provider} callback"
        )
        return None
    set_current_run_id(run.id)
    return WebhookRun(run, provider)
