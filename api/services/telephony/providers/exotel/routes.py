"""Exotel telephony routes.

Mounted under ``/api/v1/telephony`` by ``api.routes.telephony`` via the
provider registry.
"""

import hmac
import json

from fastapi import APIRouter, HTTPException, Request
from loguru import logger

from api.services.telephony.status_processor import (
    StatusCallbackRequest,
    _process_status_update,
)
from api.services.telephony.webhooks import resolve_webhook_run

router = APIRouter()


async def _parse_callback_body(request: Request) -> dict:
    content_type = request.headers.get("content-type", "")
    try:
        if "application/json" in content_type:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        return dict(await request.form())
    except Exception as e:
        logger.warning(f"Exotel status callback body parse failed: {e}")
        return {}


@router.post("/exotel/status-callback/{workflow_run_id}")
async def handle_exotel_status_callback(workflow_run_id: int, request: Request):

    callback_data = await _parse_callback_body(request)
    if not callback_data:
        return {"status": "ignored", "reason": "malformed_body"}

    logger.info(
        f"[run {workflow_run_id}] Exotel status callback: {json.dumps(callback_data)}"
    )

    webhook = await resolve_webhook_run("exotel", run_id=workflow_run_id)
    if not webhook:
        return {"status": "ignored", "reason": "workflow_run_not_found"}
    provider = webhook.provider

    is_valid = await provider.verify_inbound_signature(
        str(request.url),
        callback_data,
        dict(request.headers),
    )
    if not is_valid:
        logger.warning(f"[run {workflow_run_id}] Invalid Exotel status callback auth")
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    parsed = provider.parse_status_callback(callback_data)
    expected_call_id = None
    gathered = webhook.run.gathered_context or {}
    if isinstance(gathered, dict):
        expected_call_id = gathered.get("call_id")
    presented = parsed.get("call_id") or ""
    # Fail closed: require a run-bound CallSid and an exact match before
    # processing (covers early callbacks before metadata persist).
    if not expected_call_id or not presented:
        logger.warning(
            f"[run {workflow_run_id}] Exotel status missing CallSid binding "
            f"expected={expected_call_id!r} got={presented!r}"
        )
        raise HTTPException(status_code=403, detail="CallSid binding required")
    try:
        bound = hmac.compare_digest(
            str(expected_call_id).encode("utf-8"),
            str(presented).encode("utf-8"),
        )
    except (TypeError, UnicodeError):
        bound = False
    if not bound:
        logger.warning(
            f"[run {workflow_run_id}] Exotel status CallSid mismatch "
            f"expected={expected_call_id!r} got={presented!r}"
        )
        raise HTTPException(status_code=403, detail="CallSid mismatch")

    await _process_status_update(
        workflow_run_id,
        StatusCallbackRequest(
            call_id=parsed["call_id"],
            status=parsed["status"],
            from_number=parsed.get("from_number"),
            to_number=parsed.get("to_number"),
            direction=parsed.get("direction"),
            duration=parsed.get("duration"),
            extra=parsed.get("extra", {}),
        ),
    )
    return {"status": "success"}
