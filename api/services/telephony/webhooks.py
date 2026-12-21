"""Bind provider-specific callbacks to their stored workflow run and configuration."""

from typing import NamedTuple

from loguru import logger
from pipecat.utils.run_context import set_current_run_id

from api.db import db_client
from api.db.models import WorkflowRunModel
from api.services.telephony.base import TelephonyProvider
from api.services.telephony.factory import get_telephony_provider_for_run


class WebhookRun(NamedTuple):
    run: WorkflowRunModel
    provider: TelephonyProvider

    def matches_call(self, call_id: str | None) -> bool:
        """For callbacks with a stable call ID, require a stored binding."""
        stored = (self.run.gathered_context or {}).get("call_id")
        return isinstance(call_id, str) and bool(call_id) and call_id == stored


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
