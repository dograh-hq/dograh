"""Vonage telephony routes (webhooks, status callbacks, answer URLs).

Mounted under ``/api/v1/telephony`` by ``api.routes.telephony`` via the
provider registry — see ProviderSpec.router.
"""

import json

from fastapi import APIRouter, HTTPException, Request

from api.services.telephony.webhooks import resolve_webhook_run

router = APIRouter()


@router.get("/ncco", include_in_schema=False)
async def handle_ncco_webhook(
    workflow_id: int,
    workflow_run_id: int,
    organization_id: int,
    request: Request,
):
    """Handle NCCO (Nexmo Call Control Objects) webhook for Vonage.

    Returns JSON response instead of XML like TwiML.
    """

    webhook = await resolve_webhook_run(
        "vonage",
        run_id=workflow_run_id,
        workflow_id=workflow_id,
        organization_id=organization_id,
    )
    if not webhook:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    provider = webhook.provider

    if not await provider.verify_inbound_signature(
        str(request.url), dict(request.query_params), dict(request.headers)
    ):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    if not await webhook.verify_call(request.query_params.get("uuid")):
        raise HTTPException(status_code=404, detail="Workflow run not found")

    response_content = await provider.get_webhook_response(
        workflow_id, organization_id, workflow_run_id
    )

    return json.loads(response_content)


async def _read_json_body(request: Request) -> tuple[dict, str]:
    body_bytes = await request.body()
    try:
        raw_body = body_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=400, detail="Webhook body is not valid UTF-8"
        ) from exc
    try:
        return json.loads(raw_body or "{}"), raw_body
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Webhook body is not JSON") from exc


async def _handle_vonage_event_request(request: Request, workflow_run_id: int | None):
    event_data, raw_body = await _read_json_body(request)
    call_id = event_data.get("uuid")
    if not isinstance(call_id, str) or not call_id:
        return {"status": "ok"}
    webhook = await resolve_webhook_run(
        "vonage",
        run_id=workflow_run_id,
        call_id=call_id if workflow_run_id is None else None,
    )
    if not webhook:
        return {"status": "ok"}
    workflow_run_id = webhook.run.id
    provider = webhook.provider
    signature_valid = await provider.verify_inbound_signature(
        str(request.url), event_data, dict(request.headers), raw_body
    )
    if not signature_valid:
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    parsed_data = provider.parse_status_callback(event_data)
    if not await webhook.verify_status(request, parsed_data):
        return {"status": "ok"}

    from api.services.telephony.status_processor import (
        StatusCallbackRequest,
        _process_status_update,
    )

    status_update = StatusCallbackRequest(
        call_id=parsed_data["call_id"],
        status=parsed_data["status"],
        from_number=parsed_data.get("from_number"),
        to_number=parsed_data.get("to_number"),
        direction=parsed_data.get("direction"),
        duration=parsed_data.get("duration"),
        extra=parsed_data.get("extra", {}),
    )

    await _process_status_update(workflow_run_id, status_update)
    return {"status": "ok"}


@router.post("/vonage/events/{workflow_run_id}")
async def handle_vonage_events(
    request: Request,
    workflow_run_id: int,
):
    """Handle Vonage-specific event webhooks.

    Vonage sends all call events to a single endpoint.
    Events include: started, ringing, answered, complete, failed, etc.
    """
    return await _handle_vonage_event_request(request, workflow_run_id)


@router.post("/vonage/events")
async def handle_vonage_events_without_run(request: Request):
    """Handle application-level events by resolving the run from call UUID."""
    return await _handle_vonage_event_request(request, None)
