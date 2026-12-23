"""Start a voice run only after a provider verifies the external media session."""

import asyncio
import uuid

from fastapi import APIRouter, WebSocket
from loguru import logger
from pipecat.utils.run_context import set_current_org_id, set_current_run_id
from starlette.websockets import WebSocketDisconnect

from api.db import db_client
from api.enums import CallType
from api.services.call_concurrency import (
    CallConcurrencyLimitError,
    call_concurrency,
)
from api.services.quota_service import authorize_workflow_run_start
from api.services.telephony import registry as telephony_registry
from api.services.workflow.run_creation import prepare_workflow_run_inputs
from api.services.workflow_run_failure import mark_workflow_run_failed

router = APIRouter(prefix="/agent-stream")


@router.websocket("/{provider_name}/{workflow_uuid}")
async def agent_stream_websocket(
    websocket: WebSocket,
    provider_name: str,
    workflow_uuid: str,
):
    """Generic agent-stream WebSocket.

    ``provider_name`` is the registered telephony provider name
    (e.g. ``cloudonix``).
    """
    await websocket.accept()
    params = dict(websocket.query_params)
    params.pop("provider", None)

    spec = telephony_registry.get_optional(provider_name)
    if spec is None or spec.prepare_agent_stream is None:
        logger.warning(f"agent-stream unknown provider: {provider_name}")
        await websocket.close(code=1008, reason=f"Unknown provider: {provider_name}")
        return

    workflow = await db_client.get_workflow_by_uuid_unscoped(workflow_uuid)
    if not workflow:
        logger.warning(f"agent-stream workflow {workflow_uuid} not found")
        await websocket.close(code=1008, reason="Workflow not found")
        return

    try:
        stream = await spec.prepare_agent_stream(
            websocket, workflow.organization_id, params
        )
    except WebSocketDisconnect:
        return
    except Exception:
        logger.exception("Failed to verify agent stream")
        await websocket.close(code=1011, reason="Stream verification failed")
        return
    if stream is None:
        return

    try:
        concurrency_slot = await call_concurrency.acquire_org_slot(
            workflow.organization_id,
            source=f"agent_stream:{provider_name}",
            timeout=0,
        )
    except CallConcurrencyLimitError:
        await websocket.close(code=1008, reason="Concurrent call limit reached")
        return

    run = None
    bound = False
    try:
        from api.services.pipecat.run_pipeline import run_pipeline_telephony

        inputs = await prepare_workflow_run_inputs(db_client, workflow)
        run = await db_client.create_workflow_run(
            f"WR-AGS-{uuid.uuid4().int % 100000000:08d}",
            workflow.id,
            provider_name,
            user_id=workflow.user_id,
            call_type=CallType.INBOUND,
            initial_context={**stream.initial_context, "provider": provider_name},
            gathered_context={**stream.gathered_context, "call_id": stream.call_id},
            logs=stream.logs,
            organization_id=workflow.organization_id,
            definition_id=inputs.definition_id,
            recoverable_voice=True,
        )
        set_current_run_id(run.id)
        set_current_org_id(workflow.organization_id)
        await call_concurrency.bind_workflow_run(concurrency_slot, run.id)
        bound = True
        quota = await authorize_workflow_run_start(
            workflow_id=workflow.id,
            organization_id=workflow.organization_id,
            workflow_run_id=run.id,
        )
        if not quota.has_quota:
            reason = quota.error_message or "Quota exceeded"
            await mark_workflow_run_failed(run.id, reason, only_if_unfinished=True)
            await websocket.close(code=1008, reason=reason)
            return

        await run_pipeline_telephony(
            websocket,
            provider_name=provider_name,
            organization_id=workflow.organization_id,
            workflow_id=workflow.id,
            workflow_run_id=run.id,
            call_id=stream.call_id,
            transport_kwargs=stream.transport_kwargs,
        )
    except (Exception, asyncio.CancelledError) as exc:
        if run is not None:
            await mark_workflow_run_failed(
                run.id,
                "Agent stream stopped before completion",
                only_if_unfinished=True,
            )
        if isinstance(exc, asyncio.CancelledError):
            raise
        if not isinstance(exc, WebSocketDisconnect):
            logger.exception("Agent stream failed")
            try:
                await websocket.close(code=1011, reason="Internal server error")
            except RuntimeError:
                pass
    finally:
        if bound:
            await call_concurrency.unregister_active_call(run.id)
        else:
            await call_concurrency.release_slot(concurrency_slot)
