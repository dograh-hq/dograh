"""MCP tools for an agent's voice, speech and model settings.

Thin wrappers: the reading, validation and saving live in
`api.services.workflow.agent_settings`, which the in-app builder also imports
directly to preview a change before the user approves it.
"""

from __future__ import annotations

from typing import Any

from api.mcp_server.auth import authenticate_mcp_request
from api.mcp_server.tools._call_views import require_organization
from api.mcp_server.tracing import traced_tool
from api.services.authz.permissions import Perm
from api.services.workflow import agent_settings as agent_settings_service


@traced_tool
async def get_agent_settings(workflow_id: int) -> dict:
    """Read an agent's effective voice, speech and model settings.

    Returns `{"workflow_id", "name", "version", "version_number", "settings":
    [...], "notes": [str]}`. `version` is "draft" when the agent has unpublished
    edits, else "published". Each entry of `settings` has `field`, `label`,
    `value`, `source` and `editable`.

    `field` is the path to pass to update_agent_settings, for example
    `tts.voice`, `tts.connection`, `llm.model`, `stt.language`,
    `max_call_duration` or `model_configuration`. `source` says where the
    value comes from: `agent` (set on this agent), `organisation default`
    (the organisation's default model configuration), `shared model
    configuration` (a named configuration the agent follows) or `platform
    default` (a call setting nobody has changed). `editable` is false for
    fields that can only be changed in the UI. `options`, `min` and `max`
    appear when the field has a short list of values or a numeric range.

    Args:
        workflow_id: The agent (workflow) ID.
    """
    user = await authenticate_mcp_request(Perm.WORKFLOWS_READ)
    return await agent_settings_service.get_agent_settings(
        organization_id=require_organization(user), workflow_id=workflow_id
    )


@traced_tool
async def list_voices_and_models(
    kind: str | None = None,
    provider: str | None = None,
    query: str | None = None,
    limit: int = 30,
) -> dict:
    """List the providers, models and voices this organisation can use.

    Only providers the organisation has a connection for are listed.

    Returns `{"providers": [...], "models": [...], "voices": [...], "notes":
    [str]}`. A provider has kind, provider, name, connections (`[{"uuid",
    "name"}]`), default_model, custom_model_allowed and languages. A model has
    kind, provider, model and is_default. A voice has provider, voice_id,
    name, language, gender, accent and description.

    To switch provider, pass a connection `uuid` as `tts.connection`,
    `llm.connection` or `stt.connection` to update_agent_settings; pass a
    `model` as `<kind>.model` and a `voice_id` as `tts.voice`. `voices` is
    filled only for kind="voice". `notes` says when a provider's voices cannot
    be listed here and must be picked in the UI.

    Args:
        kind: "llm", "tts", "stt", or "voice" for TTS voices. Omit for the
            llm, tts and stt providers and models together.
        provider: Limit to one provider id or name, e.g. "elevenlabs".
        query: Case-insensitive text to match in model or voice names.
        limit: Maximum models and maximum voices to return (default 30,
            max 100).
    """
    user = await authenticate_mcp_request(Perm.WORKFLOWS_READ)
    return await agent_settings_service.list_voices_and_models(
        organization_id=require_organization(user),
        kind=kind,
        provider=provider,
        query=query,
        limit=limit,
        created_by=getattr(user, "provider_id", None),
    )


@traced_tool
async def update_agent_settings(
    workflow_id: int,
    changes: dict[str, Any],
    dry_run: bool = False,
    expected_changes: list[dict[str, Any]] | None = None,
) -> dict:
    """Change an agent's voice, speech or model settings.

    Call with dry_run=true first and show the result to the user; save with
    dry_run=false once they approve. Saving writes the agent's draft: test
    calls use it at once, live calls after the agent is published.

    With dry_run=true returns `{"valid": true, "changes": [{"field", "label",
    "from", "to"}], "warnings": [str]}` and saves nothing. With dry_run=false
    returns `{"updated": bool, "changes": [...], "warnings": [str]}`.

    `changes` in the result lists every setting whose value changes,
    including ones reset as a side effect (switching `tts.connection` to
    another provider resets that provider's voice and model). `updated` is
    false when nothing would change. An unknown field, a field that cannot be
    edited here, or an invalid value is an error naming the field and the
    values it accepts.

    Args:
        workflow_id: The agent (workflow) ID.
        changes: Field paths from get_agent_settings mapped to new values,
            e.g. {"tts.voice": "21m00Tcm4TlvDq8ikWAM", "max_call_duration": 600}.
            `model_configuration` takes "default" or a configuration name;
            `<kind>.connection` takes a connection uuid or name from
            list_voices_and_models.
        dry_run: When true, validate and report the changes without saving.
        expected_changes: The `changes` list a dry run returned. When given,
            the save is refused if it would now change anything else, because
            the settings were changed in between. Run the dry run again.
    """
    user = await authenticate_mcp_request(Perm.WORKFLOWS_WRITE)
    organization_id = require_organization(user)
    if dry_run:
        return await agent_settings_service.preview_agent_settings_update(
            organization_id=organization_id,
            workflow_id=workflow_id,
            changes=changes,
        )
    return await agent_settings_service.apply_agent_settings_update(
        organization_id=organization_id,
        workflow_id=workflow_id,
        changes=changes,
        expected_changes=expected_changes,
    )
