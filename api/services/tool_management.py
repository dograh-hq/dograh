"""Service layer for reusable tool management.

Routes and MCP tools both use this module so validation, organization
scoping of what a definition references, MCP discovery, and analytics stay
consistent.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

from loguru import logger
from redis.exceptions import RedisError

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.db.models import UserModel
from api.enums import PostHogEvent, ToolCategory, ToolStatus
from api.schemas.tool import (
    CreatedByResponse,
    CreateToolRequest,
    McpRefreshResponse,
    ToolResponse,
    UpdateToolRequest,
)
from api.services.call_concurrency.rate_limiter import rate_limiter
from api.services.posthog_tenant import capture_tenant_event
from api.services.workflow.mcp_tool_session import discover_mcp_tools
from api.services.workflow.tools.mcp_tool import (
    McpDefinitionError,
    validate_mcp_definition,
)
from api.utils.request_actor import actor_fields
from api.utils.url_security import (
    Destination,
    DestinationResolutionError,
    resolve_destination,
    validate_outbound_headers,
)


class ToolManagementError(ValueError):
    """Recoverable tool-management error with an MCP/HTTP friendly code."""

    def __init__(self, error_code: str, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status_code = status_code


async def enforce_tool_authoring_limit(organization_id: int) -> None:
    """Share the hosted budget across creation, interactive tests and MCP discovery."""
    if DEPLOYMENT_MODE == "oss":
        return
    org = await db_client.get_organization_by_id(organization_id)
    if org is None:
        raise ToolManagementError(
            "organization_not_found", "Organization not found", status_code=404
        )
    is_new = not org.created_at or org.created_at > datetime.now(UTC) - timedelta(
        days=1
    )
    try:
        allowed = await rate_limiter.acquire_token(
            organization_id,
            5 if is_new else 60,
            scope_key=f"tool_authoring:{organization_id}",
            window_seconds=60,
            raise_on_error=True,
        )
    except (RedisError, OSError) as exc:
        logger.bind(organization_id=organization_id).error(
            "Tool rate limiter unavailable"
        )
        raise ToolManagementError(
            "tool_limiter_unavailable",
            "Tool requests are temporarily unavailable. Try again shortly.",
            status_code=503,
        ) from exc
    if not allowed:
        logger.bind(
            **{
                **actor_fields(),
                "security_event": "tool_authoring_limited",
                "organization_id": organization_id,
            }
        ).warning("Tool creation and testing limit reached")
        raise ToolManagementError(
            "tool_rate_limit",
            "Tool request limit reached. Try again in a minute.",
            status_code=429,
        )


def build_tool_response(tool: Any, include_created_by: bool = False) -> ToolResponse:
    """Build a public response from a ToolModel-like object."""
    created_by = None
    if include_created_by and tool.created_by_user:
        created_by = CreatedByResponse(
            id=tool.created_by_user.id,
            provider_id=tool.created_by_user.provider_id,
        )

    return ToolResponse(
        id=tool.id,
        tool_uuid=tool.tool_uuid,
        name=tool.name,
        description=tool.description,
        category=tool.category,
        icon=tool.icon,
        icon_color=tool.icon_color,
        status=tool.status,
        definition=tool.definition,
        created_at=tool.created_at,
        updated_at=tool.updated_at,
        created_by=created_by,
    )


def _credential_uuid_from_definition(definition: dict[str, Any]) -> Optional[str]:
    config = definition.get("config")
    if not isinstance(config, dict):
        return None
    credential_uuid = config.get("credential_uuid")
    return credential_uuid if isinstance(credential_uuid, str) else None


def _credential_uuids_from_definition(definition: dict[str, Any]) -> list[str]:
    credential_uuids: list[str] = []
    top_level = _credential_uuid_from_definition(definition)
    if top_level:
        credential_uuids.append(top_level)

    config = definition.get("config")
    if isinstance(config, dict):
        resolver = config.get("resolver")
        if isinstance(resolver, dict):
            resolver_credential_uuid = resolver.get("credential_uuid")
            if isinstance(resolver_credential_uuid, str) and resolver_credential_uuid:
                credential_uuids.append(resolver_credential_uuid)

    return list(dict.fromkeys(credential_uuids))


async def fetch_credential(credential_uuid: Optional[str], organization_id: int):
    """Best-effort credential lookup for MCP auth/discovery."""
    if not credential_uuid:
        return None
    try:
        return await db_client.get_credential_by_uuid(credential_uuid, organization_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Tool credential fetch failed: {e}")
        return None


async def validate_tool_references(
    definition: dict[str, Any], *, organization_id: int
) -> None:
    """Ensure everything a definition points at belongs to the caller's org.

    A tool names other resources by id -- a credential to authenticate with,
    the agent a transfer hands the call to. The id proves the row exists and
    nothing about who owns it, so each one is fetched under the caller's
    organization and refused if it comes back empty. Checked here rather than
    where the tool runs, because there the failure lands mid-call.
    """
    for credential_uuid in _credential_uuids_from_definition(definition):
        credential = await db_client.get_credential_by_uuid(
            credential_uuid, organization_id
        )
        if not credential:
            raise ToolManagementError(
                "credential_not_found",
                (
                    f"Credential '{credential_uuid}' was not found in this "
                    "organization. Create it in the UI first, then retry with its "
                    "credential_uuid."
                ),
                status_code=404,
            )

    if definition.get("type") == ToolCategory.TRANSFER_AGENT.value:
        # Required and typed by `TransferAgentConfig`, so it is an int here.
        workflow_id = definition["config"]["workflow_id"]
        if not await db_client.get_workflow(
            workflow_id, organization_id=organization_id
        ):
            raise ToolManagementError(
                "destination_not_found",
                (
                    f"Agent '{workflow_id}' was not found in this organization. "
                    "A transfer can only hand the call to your own agents."
                ),
                status_code=404,
            )

    if definition.get("type") == ToolCategory.WHATSAPP.value:
        config = definition.get("config", {}) or {}
        cfg_id = config.get("telephony_configuration_id")
        if cfg_id is not None:
            telephony_cfg = await db_client.get_telephony_configuration_for_org(
                cfg_id, organization_id, active_only=False
            )
            if (
                not telephony_cfg
                or telephony_cfg.provider != "whatsapp"
                or telephony_cfg.inactive
            ):
                raise ToolManagementError(
                    "whatsapp_telephony_not_configured",
                    (
                        f"Selected WhatsApp telephony configuration (ID {cfg_id}) does not exist, "
                        "is inactive, or is not a WhatsApp provider."
                    ),
                    status_code=400,
                )
        else:
            wa_configs = await db_client.list_telephony_configurations_by_provider(
                organization_id=organization_id,
                provider="whatsapp",
                active_only=True,
            )
            if not wa_configs:
                raise ToolManagementError(
                    "whatsapp_telephony_not_configured",
                    "WhatsApp is not configured in Telephony settings. Please configure your WhatsApp Business Account in Telephony first.",
                    status_code=400,
                )
            deterministic_config = sorted(
                wa_configs,
                key=lambda c: (
                    not bool(getattr(c, "is_default_outbound", False)),
                    getattr(c, "id", 0),
                ),
            )[0]
            if not isinstance(definition.get("config"), dict):
                definition["config"] = {}
            definition["config"]["telephony_configuration_id"] = deterministic_config.id

    recording_ids = {
        message["recording_id"]
        for message in definition.get("messages", [])
        if message.get("type") == "audio"
    }
    if recording_ids:
        accessible_ids = await db_client.get_active_recording_ids(
            recording_ids, organization_id
        )
        if recording_ids != accessible_ids:
            raise ToolManagementError(
                "recording_not_found",
                "A tool message recording was not found in this organization.",
                status_code=404,
            )


async def validate_tool_destination(definition: dict[str, Any]) -> None:
    """Check the effective definition, including a nested transfer resolver."""
    config = definition.get("config") or {}
    category = definition.get("type")
    if category == ToolCategory.MCP.value:
        purpose, label = Destination.MCP, "MCP server"
    elif category == ToolCategory.HTTP_API.value:
        purpose, label = Destination.HTTP_TEMPLATE, "HTTP tool"
    elif category == ToolCategory.TRANSFER_CALL.value and config.get("resolver"):
        config = config["resolver"]
        purpose, label = Destination.HTTP, "Transfer resolver"
    else:
        return
    try:
        validate_outbound_headers(config.get("headers"))
    except ValueError as exc:
        raise ToolManagementError("invalid_tool_headers", str(exc)) from exc
    try:
        await resolve_destination(config.get("url"), purpose)
    except DestinationResolutionError as exc:
        raise ToolManagementError(
            f"invalid_{category}_url",
            f"Could not resolve the {label} hostname. Check the hostname or retry.",
        ) from exc
    except ValueError as exc:
        raise ToolManagementError(
            f"invalid_{category}_url",
            f"{label} URL must resolve to a public HTTP(S) destination.",
        ) from exc


async def populate_discovered_tools(
    definition: dict[str, Any], *, organization_id: int
) -> dict[str, Any]:
    """Best-effort MCP discovery before saving a tool definition.

    Non-MCP definitions pass through untouched. For MCP definitions, a dead
    server yields ``discovered_tools: []`` and does not block creation.
    """
    if not isinstance(definition, dict) or definition.get("type") != "mcp":
        return definition
    try:
        cfg = validate_mcp_definition(definition)
    except McpDefinitionError:
        return definition

    credential = await fetch_credential(cfg.get("credential_uuid"), organization_id)

    async def _run() -> list:
        try:
            return await discover_mcp_tools(
                url=cfg["url"],
                credential=credential,
                timeout_secs=cfg["timeout_secs"],
                sse_read_timeout_secs=cfg["sse_read_timeout_secs"],
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("MCP discovery failed ({})", type(e).__name__)
            return []

    discovered = await asyncio.ensure_future(_run())
    definition["config"]["discovered_tools"] = discovered
    return definition


async def _ensure_single_active_whatsapp_tool(
    organization_id: int, *, exclude_tool_uuid: str | None = None
) -> None:
    existing_wa = await db_client.get_tools_for_organization(
        organization_id=organization_id,
        status=ToolStatus.ACTIVE.value,
        category=ToolCategory.WHATSAPP.value,
    )
    if any(t.tool_uuid != exclude_tool_uuid for t in existing_wa):
        raise ToolManagementError(
            "whatsapp_tool_already_exists",
            (
                "A WhatsApp Messaging tool already exists for this organization. "
                "You can configure multiple templates within that tool."
                if exclude_tool_uuid is None
                else "An active WhatsApp Messaging tool already exists for this organization. "
                "You can configure multiple templates within that tool."
            ),
            status_code=400,
        )


async def _validate_whatsapp_telephony_for_unarchive(
    tool: Any, organization_id: int
) -> None:
    raw_def = tool.definition if isinstance(tool.definition, dict) else {}
    config = (
        raw_def.get("config", {}) if isinstance(raw_def.get("config"), dict) else {}
    )
    pinned_cfg_id = config.get("telephony_configuration_id")
    if pinned_cfg_id is not None:
        pinned_cfg = await db_client.get_telephony_configuration_for_org(
            pinned_cfg_id, organization_id, active_only=False
        )
        if not pinned_cfg or pinned_cfg.provider != "whatsapp" or pinned_cfg.inactive:
            raise ToolManagementError(
                "whatsapp_telephony_not_configured",
                (
                    f"Cannot unarchive WhatsApp tool because its configured WhatsApp telephony "
                    f"account (ID {pinned_cfg_id}) does not exist or is inactive."
                ),
                status_code=400,
            )
        return

    wa_configs = await db_client.list_telephony_configurations_by_provider(
        organization_id=organization_id,
        provider="whatsapp",
        active_only=True,
    )
    if not wa_configs:
        raise ToolManagementError(
            "whatsapp_telephony_not_configured",
            (
                "Cannot unarchive WhatsApp tool because WhatsApp is not configured in "
                "Telephony settings. Please configure your WhatsApp Business Account in "
                "Telephony first."
            ),
            status_code=400,
        )


async def create_tool_for_user(
    request: CreateToolRequest,
    user: UserModel,
    *,
    source: str = "api",
    operation_id: str | None = None,
) -> ToolResponse:
    """Create a reusable tool for the authenticated user's selected org."""
    if not user.selected_organization_id:
        raise ToolManagementError(
            "organization_required",
            "No organization selected for the user",
            status_code=400,
        )

    if operation_id is not None:
        previous = await db_client.get_tool_mutation_receipt(
            operation_id, user.selected_organization_id
        )
        if previous is not None:
            return build_tool_response(previous)

    await enforce_tool_authoring_limit(user.selected_organization_id)
    if request.category == ToolCategory.WHATSAPP.value:
        await _ensure_single_active_whatsapp_tool(user.selected_organization_id)
    definition = request.definition.model_dump()
    await validate_tool_references(
        definition, organization_id=user.selected_organization_id
    )
    await validate_tool_destination(definition)
    definition = await populate_discovered_tools(
        definition,
        organization_id=user.selected_organization_id,
    )

    tool = await db_client.create_tool(
        organization_id=user.selected_organization_id,
        user_id=user.id,
        name=request.name,
        definition=definition,
        category=request.category,
        description=request.description,
        icon=request.icon,
        icon_color=request.icon_color,
        **({"operation_id": operation_id} if operation_id is not None else {}),
    )

    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.TOOL_CREATED,
        organization_id=user.selected_organization_id,
        properties={
            "tool_name": request.name,
            "tool_category": request.category,
            "source": source,
        },
    )

    return build_tool_response(tool)


async def get_tool_for_user(
    tool_uuid: str,
    user: UserModel,
    *,
    include_archived: bool = True,
) -> ToolResponse:
    """Read one tool's full definition for the user's selected org."""
    if not user.selected_organization_id:
        raise ToolManagementError(
            "organization_required",
            "No organization selected for the user",
            status_code=400,
        )

    tool = await db_client.get_tool_by_uuid(
        tool_uuid, user.selected_organization_id, include_archived=include_archived
    )
    if not tool:
        raise ToolManagementError("tool_not_found", "Tool not found", status_code=404)

    return build_tool_response(tool, include_created_by=True)


async def update_tool_for_user(
    tool_uuid: str,
    request: UpdateToolRequest,
    user: UserModel,
    *,
    source: str = "api",
    operation_id: str | None = None,
) -> ToolResponse:
    """Apply a partial update to a tool in the user's selected org.

    `definition`, when given, is the FULL replacement definition -- not a
    field-level patch: read the tool first, change what you need, and send the
    whole definition back. Its `type` must equal the tool's existing category,
    because a tool cannot change category and the runtime dispatches on it.
    Reference checks and MCP discovery mirror `create_tool_for_user`.
    """
    if not user.selected_organization_id:
        raise ToolManagementError(
            "organization_required",
            "No organization selected for the user",
            status_code=400,
        )

    if operation_id is not None:
        previous = await db_client.get_tool_mutation_receipt(
            operation_id, user.selected_organization_id
        )
        if previous is not None:
            return build_tool_response(previous)

    existing = await db_client.get_tool_by_uuid(
        tool_uuid, user.selected_organization_id, include_archived=True
    )
    if not existing:
        raise ToolManagementError("tool_not_found", "Tool not found", status_code=404)

    if request.status is not None:
        valid_statuses = [s.value for s in ToolStatus]
        if request.status not in valid_statuses:
            raise ToolManagementError(
                "validation_error",
                f"Invalid status '{request.status}'. Must be one of: "
                f"{', '.join(valid_statuses)}.",
            )

    if (
        request.status == ToolStatus.ACTIVE.value
        and existing.category == ToolCategory.WHATSAPP.value
    ):
        await _ensure_single_active_whatsapp_tool(
            user.selected_organization_id, exclude_tool_uuid=tool_uuid
        )

    definition = None
    if request.definition is not None:
        definition = request.definition.model_dump()
        if definition.get("type") != existing.category:
            raise ToolManagementError(
                "category_mismatch",
                (
                    f"This tool's category is '{existing.category}', and a tool "
                    f"cannot change category. The supplied definition has type "
                    f"'{definition.get('type')}'. Create a new tool instead."
                ),
            )
        await validate_tool_references(
            definition, organization_id=user.selected_organization_id
        )
        if existing.category in {
            ToolCategory.MCP.value,
            ToolCategory.HTTP_API.value,
        } or definition.get("config", {}).get("resolver"):
            await enforce_tool_authoring_limit(user.selected_organization_id)
        await validate_tool_destination(definition)
        definition = await populate_discovered_tools(
            definition,
            organization_id=user.selected_organization_id,
        )

    elif (
        request.status == ToolStatus.ACTIVE.value
        and existing.status == ToolStatus.ARCHIVED.value
    ):
        if existing.category == ToolCategory.WHATSAPP.value:
            await _validate_whatsapp_telephony_for_unarchive(
                existing, user.selected_organization_id
            )
        await validate_tool_destination(existing.definition)

    tool = await db_client.update_tool(
        tool_uuid=tool_uuid,
        organization_id=user.selected_organization_id,
        name=request.name,
        description=request.description,
        definition=definition,
        icon=request.icon,
        icon_color=request.icon_color,
        status=request.status,
        **({"operation_id": operation_id} if operation_id is not None else {}),
    )
    if not tool:
        raise ToolManagementError("tool_not_found", "Tool not found", status_code=404)

    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.TOOL_UPDATED,
        organization_id=user.selected_organization_id,
        properties={
            "tool_name": tool.name,
            "tool_category": tool.category,
            "source": source,
        },
    )

    return build_tool_response(tool, include_created_by=source == "api")


async def unarchive_tool_for_user(tool_uuid: str, user: UserModel) -> ToolResponse:
    organization_id = user.selected_organization_id
    if not organization_id:
        raise ToolManagementError(
            "organization_required", "No organization selected for the user"
        )
    existing = await db_client.get_tool_by_uuid(
        tool_uuid, organization_id, include_archived=True
    )
    if not existing:
        raise ToolManagementError("tool_not_found", "Tool not found", status_code=404)
    if existing.category == ToolCategory.WHATSAPP.value:
        await _ensure_single_active_whatsapp_tool(
            organization_id, exclude_tool_uuid=tool_uuid
        )
        await _validate_whatsapp_telephony_for_unarchive(existing, organization_id)
    await validate_tool_destination(existing.definition)
    tool = await db_client.unarchive_tool(tool_uuid, organization_id)
    if not tool:
        raise ToolManagementError("tool_not_found", "Tool not found", status_code=404)
    return build_tool_response(tool)


async def refresh_mcp_tool_for_user(
    tool_uuid: str,
    user: UserModel,
) -> McpRefreshResponse:
    """Refresh cached MCP catalog for a tool owned by the user's org."""
    if not user.selected_organization_id:
        raise ToolManagementError(
            "organization_required",
            "No organization selected for the user",
            status_code=400,
        )

    tool = await db_client.get_tool_by_uuid(
        tool_uuid, user.selected_organization_id, include_archived=True
    )
    if not tool:
        raise ToolManagementError("tool_not_found", "Tool not found", status_code=404)
    if tool.category != ToolCategory.MCP.value:
        raise ToolManagementError(
            "not_mcp_tool", "Tool is not an MCP tool", status_code=400
        )

    try:
        cfg = validate_mcp_definition(tool.definition)
    except McpDefinitionError as e:
        raise ToolManagementError(
            "invalid_mcp_definition",
            f"Invalid MCP definition: {e}",
            status_code=400,
        ) from e

    await enforce_tool_authoring_limit(user.selected_organization_id)
    await validate_tool_destination(tool.definition)
    credential = await fetch_credential(
        cfg.get("credential_uuid"), user.selected_organization_id
    )

    try:
        discovered = await discover_mcp_tools(
            url=cfg["url"],
            credential=credential,
            timeout_secs=cfg["timeout_secs"],
            sse_read_timeout_secs=cfg["sse_read_timeout_secs"],
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("MCP refresh discovery failed ({})", type(e).__name__)
        discovered = []

    if not discovered:
        error = (
            f"Could not reach the MCP server at {cfg['url']} "
            f"(or it exposes no tools). Previously cached list retained."
        )
        return McpRefreshResponse(tool_uuid=tool_uuid, discovered_tools=[], error=error)

    new_def = dict(tool.definition or {})
    new_def["config"] = {**new_def.get("config", {}), "discovered_tools": discovered}
    await db_client.update_tool(
        tool_uuid=tool_uuid,
        organization_id=user.selected_organization_id,
        definition=new_def,
    )
    return McpRefreshResponse(
        tool_uuid=tool_uuid, discovered_tools=discovered, error=None
    )
