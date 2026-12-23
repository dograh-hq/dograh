"""Start a voice run only after a provider verifies the external media session."""

import uuid

from fastapi import APIRouter, WebSocket
from loguru import logger
from starlette.websockets import WebSocketDisconnect

from api.db import db_client
from api.db.workflow_run_client import DuplicateInboundCall
from api.services.call_concurrency import (
    CallConcurrencyLimitError,
    call_concurrency,
)
from api.services.telephony import registry as telephony_registry
from api.services.telephony.inbound_call import (
    InboundCall,
    InboundQuotaExceeded,
    admit_inbound_call,
)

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

    from api.services.pipecat.run_pipeline import run_pipeline_telephony

    call = InboundCall(
        provider=provider_name,
        call_id=stream.call_id,
        initial_context=stream.initial_context,
        gathered_context=stream.gathered_context,
        logs=stream.logs,
    )
    try:
        async with admit_inbound_call(
            db_client,
            workflow,
            workflow.organization_id,
            call,
            source=f"agent_stream:{provider_name}",
            name=f"WR-AGS-{uuid.uuid4().int % 100000000:08d}",
        ) as run:
            await run_pipeline_telephony(
                websocket,
                provider_name=provider_name,
                organization_id=workflow.organization_id,
                workflow_id=workflow.id,
                workflow_run_id=run.id,
                call_id=stream.call_id,
                transport_kwargs=stream.transport_kwargs,
            )
        await call_concurrency.unregister_active_call(run.id)
    except CallConcurrencyLimitError:
        await websocket.close(code=1008, reason="Concurrent call limit reached")
    except (DuplicateInboundCall, InboundQuotaExceeded) as exc:
        await websocket.close(code=1008, reason=str(exc) or "Call already handled")
    except WebSocketDisconnect:
        return
    except Exception:
        logger.exception("Agent stream failed")
        try:
            await websocket.close(code=1011, reason="Internal server error")
        except RuntimeError:
            pass
