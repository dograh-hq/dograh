"""Pulse telephony routes.

Mounted under ``/api/v1/telephony`` by ``api.routes.telephony`` via the
provider registry.

Pulse inbound has no HTTP webhook: ``configure_inbound`` binds each CLI number
to ``wss://…/api/v1/telephony/pulse/inbound/{inbound_ws_token}`` and Pulse opens
that socket directly when a call arrives. This handler therefore does the work
``/inbound/run`` does for webhook providers — resolve the config and number,
create the run, check quota — before handing the socket to the pipeline.
"""

from fastapi import APIRouter, WebSocket
from loguru import logger
from pipecat.utils.run_context import set_current_org_id, set_current_run_id
from starlette.websockets import WebSocketDisconnect

from api.db import db_client
from api.services.call_concurrency import (
    CallConcurrencyLimitError,
    call_concurrency,
)
from api.services.quota_service import authorize_workflow_run_start
from api.services.telephony.factory import get_telephony_provider_by_id
from api.services.workflow_run_failure import mark_workflow_run_failed

from . import INBOUND_WS_TOKEN_FIELD
from .provider import (
    PulseHandshakeError,
    PulseProvider,
    read_pulse_handshake,
    stream_ids,
)

router = APIRouter()


async def _close(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except RuntimeError:
        pass  # already closed


async def _find_route(inbound_token: str, normalized):
    """Match (config, phone_row) by the URL token and the called number.

    ``to`` should be our CLI number on an inbound call; ``from`` is tried as a
    fallback because the inbound start-event orientation has not been
    confirmed against a live inbound call.
    """
    for number in (normalized.to_number, normalized.from_number):
        if not number:
            continue
        match = await db_client.find_inbound_route_by_account(
            provider=PulseProvider.PROVIDER_NAME,
            account_id_field=INBOUND_WS_TOKEN_FIELD,
            account_id=inbound_token,
            to_number=number,
            country_hint="IN",
            account_id_is_secret=True,
        )
        if match:
            return match, number
    return None, None


@router.websocket("/pulse/inbound/{inbound_token}")
async def pulse_inbound_websocket(websocket: WebSocket, inbound_token: str):
    await websocket.accept()

    try:
        start_msg = await read_pulse_handshake(websocket)
    except PulseHandshakeError as e:
        logger.warning(f"[Pulse inbound] handshake failed: {e.reason}")
        await _close(websocket, e.code, e.reason)
        return
    except WebSocketDisconnect:
        return

    normalized = PulseProvider.parse_inbound_webhook(start_msg)
    stream_sid, call_sid = stream_ids(start_msg)
    logger.info(
        f"[Pulse inbound] start call_sid={call_sid} from={normalized.from_number} "
        f"to={normalized.to_number} direction={normalized.direction}"
    )

    match, called_number = await _find_route(inbound_token, normalized)
    if not match:
        # Covers both an unknown token and a number not on that config, so a
        # caller probing tokens learns nothing either way.
        logger.warning(
            f"[Pulse inbound] no route for call_sid={call_sid} "
            f"from={normalized.from_number} to={normalized.to_number}"
        )
        await _close(websocket, 4404, "No inbound route")
        return

    config, phone_row = match
    organization_id = config.organization_id
    set_current_org_id(organization_id)
    if called_number != normalized.to_number:
        # Keep the run's caller/called numbers oriented correctly.
        normalized.from_number, normalized.to_number = (
            normalized.to_number,
            normalized.from_number,
        )

    if not phone_row.inbound_workflow_id:
        logger.warning(
            f"[Pulse inbound] number {phone_row.address} has no inbound workflow"
        )
        await _close(websocket, 4404, "No inbound workflow assigned")
        return

    workflow = await db_client.get_workflow(
        phone_row.inbound_workflow_id, organization_id=organization_id
    )
    if not workflow:
        await _close(websocket, 4404, "Workflow not found")
        return

    try:
        concurrency_slot = await call_concurrency.acquire_org_slot(
            organization_id, source="inbound:pulse", timeout=0
        )
    except CallConcurrencyLimitError:
        await _close(websocket, 4429, "Concurrent call limit reached")
        return

    # Shared with the /inbound/run dispatcher so both inbound paths create
    # identically shaped runs. Imported lazily: this module is itself loaded
    # while api.routes.telephony is being imported.
    from api.routes.telephony import _create_inbound_workflow_run

    workflow_run_id = None
    try:
        workflow_run_id = await _create_inbound_workflow_run(
            workflow.id,
            workflow.user_id,
            organization_id,
            PulseProvider.PROVIDER_NAME,
            normalized,
            telephony_configuration_id=config.id,
            from_phone_number_id=phone_row.id,
        )
        await call_concurrency.bind_workflow_run(concurrency_slot, workflow_run_id)
        set_current_run_id(workflow_run_id)

        quota_result = await authorize_workflow_run_start(
            workflow_id=workflow.id,
            organization_id=organization_id,
            workflow_run_id=workflow_run_id,
        )
        if not quota_result.has_quota:
            logger.warning(
                f"[Pulse inbound] quota exceeded for org {organization_id}: "
                f"{quota_result.error_message}"
            )
            await mark_workflow_run_failed(
                workflow_run_id, quota_result.error_message or "Quota exceeded"
            )
            await call_concurrency.release_workflow_run_slot(workflow_run_id)
            await _close(websocket, 4402, "Quota exceeded")
            return

        provider = await get_telephony_provider_by_id(config.id, organization_id)
    except Exception as e:
        logger.error(f"[Pulse inbound] failed to start call {call_sid}: {e}")
        if workflow_run_id:
            await mark_workflow_run_failed(
                workflow_run_id, f"Inbound call failed to start: {e}"
            )
            await call_concurrency.release_workflow_run_slot(workflow_run_id)
        else:
            await call_concurrency.release_slot(concurrency_slot)
        await _close(websocket, 1011, "Internal server error")
        return

    try:
        await provider.run_stream(
            websocket,
            workflow_id=workflow.id,
            organization_id=organization_id,
            workflow_run_id=workflow_run_id,
            stream_sid=stream_sid,
            call_sid=call_sid,
        )
    except WebSocketDisconnect as e:
        logger.info(f"[Pulse inbound] disconnected: code={e.code} reason={e.reason}")
    except Exception as e:
        # run_pipeline_telephony logs the traceback; the run is ours to close,
        # otherwise it stays "running" (or the call-log backfill later marks a
        # call the bot never spoke on as completed).
        logger.error(f"[Pulse inbound] pipeline error for run {workflow_run_id}: {e}")
        await mark_workflow_run_failed(
            workflow_run_id, f"Inbound call pipeline failed: {e}"
        )
        await call_concurrency.release_workflow_run_slot(workflow_run_id)
        await _close(websocket, 1011, "Internal server error")
