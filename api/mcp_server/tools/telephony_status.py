"""MCP tool reporting whether the organization, and one agent, can take calls.

Reads the same stored facts the Telephony settings page does — configurations,
their setup checklists, phone numbers and inbound routing — and nothing that
could be used to place a call on the customer's account: credentials, tokens,
SIP passwords and auth headers never leave the database row.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from api.db import db_client
from api.mcp_server.auth import authenticate_mcp_request
from api.mcp_server.tools._call_views import require_organization
from api.mcp_server.tracing import traced_tool
from api.services.authz.permissions import Perm
from api.services.telephony import registry as telephony_registry
from api.services.telephony.factory import get_setup_checklist
from api.services.telephony.outbound_readiness import (
    OutboundConfigurationNotFoundError,
    OutboundSetupIncompleteError,
    resolve_outbound_configuration_id,
)

_TELEPHONY_PAGE_HINT = "Fix this on the Telephony page."


@traced_tool
async def get_telephony_status(workflow_id: int | None = None) -> dict:
    """Report telephony readiness for the organization and, optionally, an agent.

    Use it to answer "can this agent take or place phone calls, and if not,
    what is missing". It reads stored setup only and places no call.

    Returns three parts. `configurations`: each with id, name, provider,
    active, inactive_reason, is_default, supports_outbound,
    ready_for_outbound, blocking_reason (null when it can place outbound
    calls) and setup_steps (key, title, state "done" or "pending",
    blocks_outbound, description). `phone_numbers`: each with id, number,
    type, label, configuration_id, active, is_default_caller_id and
    inbound_agent (`{"workflow_id", "name"}` of the agent it routes inbound
    calls to, or null). `agent`, only when workflow_id is given:
    can_receive_inbound, receive_inbound_reason, inbound_numbers,
    can_place_outbound, place_outbound_reason and outbound_configuration_id;
    each reason is null when its boolean is true. The inbound fields are this
    agent's. The outbound ones are the organization's: every agent places
    outbound calls through the same configuration.

    Phone numbers are shown in full: they are the organisation's own numbers.
    Credentials are never returned.

    Args:
        workflow_id: Optional agent id. When given, the result includes
            `agent` with whether that agent can receive inbound calls and
            whether the organization can place outbound calls.
    """
    user = await authenticate_mcp_request(Perm.SETTINGS_READ)
    organization_id = require_organization(user)

    workflow = None
    if workflow_id is not None:
        workflow = await db_client.get_workflow(
            workflow_id, organization_id=organization_id
        )
        if not workflow:
            raise HTTPException(
                status_code=404, detail=f"Agent {workflow_id} not found"
            )

    rows = await db_client.list_telephony_configurations(organization_id)
    numbers = await db_client.list_phone_numbers_with_workflow_for_organization(
        organization_id
    )
    numbers_by_config: dict[int, list[Any]] = {}
    for number, _workflow_name in numbers:
        numbers_by_config.setdefault(number.telephony_configuration_id, []).append(
            number
        )

    configurations = [
        await _configuration_status(row, numbers_by_config.get(row.id, []))
        for row in rows
    ]
    phone_numbers = [
        {
            "id": number.id,
            "number": number.address,
            "type": number.address_type,
            "label": number.label,
            "configuration_id": number.telephony_configuration_id,
            "active": bool(number.is_active),
            "is_default_caller_id": bool(number.is_default_caller_id),
            "inbound_agent": (
                {"workflow_id": number.inbound_workflow_id, "name": workflow_name}
                if number.inbound_workflow_id and workflow_name is not None
                else None
            ),
        }
        for number, workflow_name in numbers
    ]

    notes: list[str] = []
    if not configurations:
        notes.append(
            "No telephony configuration exists yet. Phone calls need one; "
            "browser test calls work without it."
        )

    result: dict[str, Any] = {
        "configurations": configurations,
        "phone_numbers": phone_numbers,
        "notes": notes,
    }
    if workflow is not None:
        result["agent"] = await _agent_status(
            workflow, organization_id, configurations, phone_numbers
        )
    return result


async def _configuration_status(row: Any, numbers: list[Any]) -> dict:
    spec = telephony_registry.get_optional(row.provider)
    active_numbers = [number for number in numbers if number.is_active]
    trunks = (
        await db_client.list_trunks_for_config(row.id)
        if spec is not None and spec.supports_trunks
        else []
    )
    # Built from the stored credentials: the checklist reports whether a field
    # is set, never what it holds.
    checklist = get_setup_checklist(
        row.provider,
        row.credentials or {},
        active_phone_number_count=len(active_numbers),
        inbound_routed_phone_number_count=len(
            [number for number in active_numbers if number.inbound_workflow_id]
        ),
        enabled_trunk_count=len([trunk for trunk in trunks if trunk.enabled]),
        unassigned_active_phone_number_count=len(
            [number for number in active_numbers if number.telephony_trunk_id is None]
        ),
    )
    supports_outbound = bool(spec and spec.supports_outbound)

    if row.inactive:
        blocking_reason = "This configuration is inactive" + (
            f": {row.inactive_reason}" if row.inactive_reason else "."
        )
    elif spec is None:
        blocking_reason = f"Provider '{row.provider}' is unavailable."
    elif not supports_outbound:
        blocking_reason = "This provider receives calls only and cannot place them."
    elif checklist is not None and not checklist.ready_for_outbound:
        blocking_reason = (
            checklist.outbound_blocked_reason
            or "Complete the required telephony setup before placing a call."
        )
    else:
        blocking_reason = None

    return {
        "id": row.id,
        "name": row.name,
        "provider": row.provider,
        "active": not row.inactive,
        "inactive_reason": row.inactive_reason if row.inactive else None,
        "is_default": bool(row.is_default_outbound),
        "supports_outbound": supports_outbound,
        "ready_for_outbound": blocking_reason is None,
        "blocking_reason": blocking_reason,
        "setup_steps": [
            {
                "key": step.key,
                "title": step.title,
                "state": "done" if step.complete else "pending",
                "blocks_outbound": step.blocks_outbound,
                "description": step.description,
            }
            for step in (checklist.steps if checklist else [])
        ],
    }


async def _agent_status(
    workflow: Any,
    organization_id: int,
    configurations: list[dict],
    phone_numbers: list[dict],
) -> dict:
    configuration_by_id = {item["id"]: item for item in configurations}
    routed = [
        number
        for number in phone_numbers
        if (number["inbound_agent"] or {}).get("workflow_id") == workflow.id
    ]
    reachable = [
        number
        for number in routed
        if number["active"]
        and configuration_by_id.get(number["configuration_id"], {}).get("active")
    ]
    if reachable:
        receive_reason = None
    elif not routed:
        receive_reason = (
            "No phone number routes inbound calls to this agent. Assign this "
            "agent to a number on the Telephony page."
        )
    elif not any(number["active"] for number in routed):
        receive_reason = (
            f"The number(s) routed to this agent are inactive: "
            f"{', '.join(number['number'] for number in routed)}."
        )
    else:
        receive_reason = (
            "The number(s) routed to this agent belong to an inactive "
            f"telephony configuration. {_TELEPHONY_PAGE_HINT}"
        )

    outbound_configuration_id = None
    place_reason = None
    try:
        # The same pre-flight a test call or campaign runs before dialing.
        outbound_configuration_id = await resolve_outbound_configuration_id(
            None, organization_id, db=db_client
        )
    except OutboundSetupIncompleteError as exc:
        place_reason = str(exc)
    except OutboundConfigurationNotFoundError:
        place_reason = (
            "No active telephony configuration exists for this organization. "
            "Add one on the Telephony page."
        )

    return {
        "workflow_id": workflow.id,
        "name": workflow.name,
        "can_receive_inbound": bool(reachable),
        "receive_inbound_reason": receive_reason,
        "inbound_numbers": [number["number"] for number in reachable],
        "can_place_outbound": outbound_configuration_id is not None,
        "place_outbound_reason": place_reason,
        "outbound_configuration_id": outbound_configuration_id,
    }
