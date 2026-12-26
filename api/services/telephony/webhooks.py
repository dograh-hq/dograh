"""Bind provider-specific callbacks to their stored workflow run and configuration."""

import asyncio
import hmac
import re
from typing import NamedTuple

from fastapi import HTTPException, Request
from loguru import logger
from pipecat.utils.run_context import set_current_run_id

from api.db import db_client
from api.db.models import TelephonyConfigurationModel, WorkflowRunModel
from api.db.workflow_run_client import matches_outbound_attempt
from api.enums import TelephonyCallStatus
from api.services.telephony.base import TERMINAL_CALL_STATUSES, TelephonyProvider
from api.services.telephony.factory import get_telephony_provider_for_run


async def wait_for_call_binding(
    db, provider: str, call_id: str, *, delays: tuple[float, ...]
):
    """Wait for an authoritative outbound response, never trust a media hint."""
    for delay in (0, *delays):
        if delay:
            await asyncio.sleep(delay)
        run = await db.get_telephony_webhook_run(provider, call_id=call_id)
        if run is not None:
            return run
    return None


async def resolve_early_outbound_call(
    db,
    *,
    provider: str,
    run_id: int,
    call_id: str,
    verified_configs: list[TelephonyConfigurationModel],
    terminal_attempt_id: str | None,
) -> WorkflowRunModel | None:
    """Handle a verified provider event arriving before the placement response.

    A run ID locates a candidate only. To attach a missing call ID we also
    require proof from the provider's terminal record, an exact configuration
    match and the same pending attempt under the run lock.
    """
    retry = False
    for config in verified_configs:
        pending = await db.get_telephony_webhook_run(
            provider, run_id=run_id, organization_id=config.organization_id
        )
        if (
            not pending
            or pending.is_completed
            or (pending.initial_context or {}).get("telephony_configuration_id")
            != config.id
        ):
            continue
        context = pending.gathered_context or {}
        if context.get("call_id"):
            break
        if not context.get("call_initiation_uncertain"):
            raise HTTPException(status_code=503, detail="Call initiation pending")
        if terminal_attempt_id and matches_outbound_attempt(
            pending, terminal_attempt_id
        ):
            retry = not await db.bind_verified_outbound_call(
                run_id,
                organization_id=config.organization_id,
                provider=provider,
                config_id=config.id,
                attempt_id=terminal_attempt_id,
                call_id=call_id,
            )
        break
    else:
        return None
    # The original response or another callback may have won the race.
    run = await db.get_telephony_webhook_run(
        provider, call_id=call_id, run_id=run_id, organization_id=config.organization_id
    )
    if retry and run is None:
        raise HTTPException(status_code=503, detail="Call recovery pending")
    if (
        run
        and run.id == run_id
        and run.workflow.organization_id == config.organization_id
        and (run.initial_context or {}).get("telephony_configuration_id") == config.id
    ):
        return run
    return None


class WebhookRun(NamedTuple):
    run: WorkflowRunModel
    provider: TelephonyProvider

    async def verify_status(
        self, request: Request, parsed: dict, request_id: str | None = None
    ) -> bool:
        """Call only after authenticating the provider's status webhook."""
        status = TelephonyCallStatus.from_raw(parsed.get("status"))
        return await self.verify_call(
            parsed.get("call_id"),
            request_id,
            terminal_attempt_id=request.query_params.get("attempt_token")
            if status in TERMINAL_CALL_STATUSES
            else None,
        )

    async def _confirm_terminal_attempt(
        self, run: WorkflowRunModel, call_id: str, token: str
    ) -> bool:
        # A URL capability authenticates delivery but may not cover the body.
        # Require the same attempt AND a terminal call in the carrier account.
        initial = run.initial_context or {}
        config_id = initial.get("telephony_configuration_id")
        destination = initial.get("called_number")
        if (
            not config_id
            or not isinstance(destination, str)
            or not destination
            or not matches_outbound_attempt(run, token)
            or not re.fullmatch(r"[A-Za-z0-9_:+-][A-Za-z0-9_.:+=-]{0,511}", call_id)
        ):
            return False
        try:
            async with asyncio.timeout(4):
                data = await self.provider.get_call_status(call_id)
                confirmed = self.provider.parse_call_record(data).confirms(
                    call_id, destination
                )
        except Exception:
            logger.warning("Could not verify terminal placement for run {}", run.id)
            confirmed = False
        if not confirmed:
            raise HTTPException(
                503, "Carrier confirmation pending", headers={"Retry-After": "1"}
            )
        return await db_client.bind_verified_outbound_call(
            run.id,
            organization_id=run.workflow.organization_id,
            provider=self.provider.PROVIDER_NAME,
            config_id=config_id,
            attempt_id=token,
            call_id=call_id,
            expected_destination=destination,
        )

    async def _reload(self) -> WorkflowRunModel | None:
        run = await db_client.get_telephony_webhook_run(
            self.run.mode,
            run_id=self.run.id,
            workflow_id=self.run.workflow_id,
            organization_id=self.run.workflow.organization_id,
        )
        key = "telephony_configuration_id"
        if not run or (run.initial_context or {}).get(key) != (
            self.run.initial_context or {}
        ).get(key):
            return None
        return run

    async def verify_call(
        self,
        call_id: str | None,
        request_id: str | None = None,
        *,
        plivo_answer_to: str | None = None,
        terminal_attempt_id: str | None = None,
    ) -> bool:
        """After signature verification, wait for the outbound worker's binding.

        Only a verified terminal event for the same uncertain placement can
        recover a missing binding. Media, answer and ringing never can.
        """
        if not isinstance(call_id, str) or not call_id:
            return False
        run = self.run
        for delay in (0.05, 0.1, 0.2, 0.4, 0.8):
            context = run.gathered_context or {}
            if context.get("call_id") or (
                terminal_attempt_id and context.get("call_initiation_uncertain")
            ):
                break
            if run.is_completed:
                return False
            await asyncio.sleep(delay)
            run = await self._reload()
            if run is None:
                return False
        context = run.gathered_context or {}
        if (
            terminal_attempt_id
            and not run.is_completed
            and not context.get("call_id")
            and context.get("call_initiation_uncertain") is True
        ):
            if await self._confirm_terminal_attempt(run, call_id, terminal_attempt_id):
                return True
            # A simultaneous callback may already have bound this call.
            run = await self._reload()
            if run is None:
                return False
            context = run.gathered_context or {}
        bound = context.get("call_id")
        if not bound:
            raise HTTPException(
                503, "Call binding pending", headers={"Retry-After": "1"}
            )
        if not isinstance(bound, str):
            return False
        try:
            if hmac.compare_digest(bound.encode(), call_id.encode()):
                return True
        except UnicodeError:
            # A JSON string can contain an unpaired surrogate.
            return False
        if run.mode == "plivo" and "plivo_request_uuid" not in context:
            # Older dialers stored only the request UUID as call_id. Require
            # its signed echo, or the signed answer URL and exact destination
            # when the carrier omits RequestUUID. Never infer this from a
            # status event that only includes a different call ID.
            initial = run.initial_context or {}
            config = initial.get("telephony_configuration_id")
            destination = initial.get("called_number")
            if not config or request_id not in (None, bound):
                return False
            if request_id is None and not (
                isinstance(plivo_answer_to, str)
                and isinstance(destination, str)
                and destination.removeprefix("+")
                and plivo_answer_to.removeprefix("+") == destination.removeprefix("+")
            ):
                return False
            return await db_client.promote_telephony_call(
                run_id=run.id,
                organization_id=run.workflow.organization_id,
                provider=run.mode,
                request_id=bound,
                call_id=call_id,
                legacy_plivo_config_id=config,
            )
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
