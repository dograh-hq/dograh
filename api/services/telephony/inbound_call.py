"""Shared admission for authenticated inbound calls, up to media handoff."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field

from pipecat.utils.run_context import set_current_org_id, set_current_run_id

from api.db.models import WorkflowModel, WorkflowRunModel
from api.enums import CallType
from api.services.call_concurrency import (
    WorkflowRunSlotAlreadyBoundError,
    call_concurrency,
)
from api.services.contacts import inbound_lead_context
from api.services.quota_service import authorize_workflow_run_start
from api.services.telephony.base import NormalizedInboundData
from api.services.workflow.run_creation import prepare_workflow_run_inputs
from api.services.workflow_run_failure import mark_workflow_run_failed


class InboundQuotaExceeded(Exception):
    """Reject at the protocol boundary after recording the quota failure."""


class InboundCallEnded(Exception):
    """The carrier ended the call during admission."""


@dataclass(frozen=True)
class InboundCall:
    """Only verified metadata belongs here. Keep transport credentials out."""

    provider: str
    call_id: str
    initial_context: dict
    gathered_context: dict = field(default_factory=dict)
    logs: dict = field(default_factory=dict)
    config_scoped_id: bool = False

    @classmethod
    def from_webhook(
        cls, data: NormalizedInboundData, config_id: int, phone_number_id: int | None
    ) -> "InboundCall":
        return cls(
            provider=data.provider,
            call_id=data.call_id,
            initial_context={
                "caller_number": data.from_number,
                "called_number": data.to_number,
                "telephony_configuration_id": config_id,
            },
            gathered_context={"sip_call_id": data.sip_call_id}
            if data.sip_call_id
            else {},
            logs={
                "inbound_webhook": {
                    "account_id": data.account_id,
                    "from_country": data.from_country,
                    "to_country": data.to_country,
                    "from_phone_number_id": phone_number_id,
                    "raw_webhook_data": data.raw_data,
                    **({"sip_headers": data.sip_headers} if data.sip_headers else {}),
                }
            },
        )


@asynccontextmanager
async def admit_inbound_call(
    db,
    workflow: WorkflowModel,
    organization_id: int,
    call: InboundCall,
    *,
    name: str | None = None,
    source: str | None = None,
    prepare_context: Callable[[int | None], Awaitable[dict]] | None = None,
    before_bind: Callable[[], Awaitable[None]] | None = None,
) -> AsyncIterator[WorkflowRunModel]:
    """Reserve capacity after authentication and transfer it on successful exit.

    The run must exist before quota authorization so hosted deployments can
    persist their billing correlation ID. Setup failures own only their slot.
    """
    if not isinstance(call.call_id, str) or not call.call_id.strip():
        raise ValueError("Missing inbound call ID")
    # Redis may already have reserved capacity when the caller disconnects.
    acquisition = asyncio.create_task(
        call_concurrency.acquire_org_slot(
            organization_id, source=source or f"inbound:{call.provider}", timeout=0
        )
    )
    try:
        slot = await asyncio.shield(acquisition)
    except asyncio.CancelledError:
        with suppress(Exception):
            slot = await acquisition
            await call_concurrency.release_slot(slot)
        raise
    run = None
    bound = False
    try:
        inputs = await prepare_workflow_run_inputs(db, workflow)
        context = await prepare_context(inputs.definition_id) if prepare_context else {}
        direction = call.initial_context.get("direction") or "inbound"
        phone = call.initial_context.get(
            "caller_number" if direction == "inbound" else "called_number"
        )
        lead = (
            await inbound_lead_context(organization_id, workflow.id, phone)
            if direction == "inbound" and phone
            else {}
        )
        run = await db.create_workflow_run(
            name or f"WR-TEL-IN-{uuid.uuid4().int % 100000000:08d}",
            workflow.id,
            call.provider,
            user_id=workflow.user_id,
            call_type=CallType.INBOUND,
            contact_phone=phone,
            initial_context={
                **context,
                **lead,
                **call.initial_context,
                # An externally initiated agent stream can carry an outbound call.
                "direction": direction,
                "provider": call.provider,
            },
            gathered_context={**call.gathered_context, "call_id": call.call_id},
            logs=call.logs,
            organization_id=organization_id,
            inbound_config_scope=call.config_scoped_id,
            recoverable_voice=True,
            definition_id=inputs.definition_id,
            use_draft=inputs.use_draft,
        )
        set_current_run_id(run.id)
        set_current_org_id(organization_id)
        if before_bind:
            await before_bind()
        await call_concurrency.bind_workflow_run(slot, run.id)
        bound = True
        quota = await authorize_workflow_run_start(
            workflow_id=workflow.id,
            organization_id=organization_id,
            workflow_run_id=run.id,
        )
        if not quota.has_quota:
            raise InboundQuotaExceeded(quota.error_message or "Quota exceeded")
        yield run
    except (Exception, asyncio.CancelledError) as exc:
        try:
            if run is not None:
                reason = (
                    str(exc)
                    if isinstance(exc, (InboundCallEnded, InboundQuotaExceeded))
                    else "Inbound call failed to start"
                )
                await mark_workflow_run_failed(
                    run.id,
                    reason,
                    organization_id=organization_id,
                )
        finally:
            if bound:
                await call_concurrency.unregister_active_call(run.id)
            elif not isinstance(exc, WorkflowRunSlotAlreadyBoundError):
                # bind_workflow_run already releases a losing reservation.
                await call_concurrency.release_slot(slot)
        raise
