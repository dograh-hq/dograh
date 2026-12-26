"""Private link configuration and the voice limits shared by all agent links."""

import re
from datetime import UTC, datetime

from fastapi import HTTPException

from api.db.models import EmbedTokenModel, WorkflowModel
from api.services.call_concurrency.rate_limiter import rate_limiter
from api.services.configuration.model_connections import resolve_model_configuration
from api.services.configuration.run_model_configuration import (
    get_workflow_model_override,
    validate_workflow_model_compatibility,
)
from api.services.workflow.embed_context import MAX_KEY_LENGTH
from api.services.workflow.initial_context import RUN_OWNED_FIELDS
from api.services.workflow.workflow_graph import extract_template_variables
from api.utils.template_renderer import TEMPLATE_VAR_PATTERN, is_builtin_variable

MAX_CALL_SECONDS = 300


def valid_variable(name: str) -> bool:
    return (
        len(name) <= MAX_KEY_LENGTH
        and bool(re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", name))
        and name not in RUN_OWNED_FIELDS
        and name not in {"__proto__", "prototype", "constructor"}
        and not is_builtin_variable(name)
    )


def suggested_variables(workflow: WorkflowModel) -> list[str]:
    """Use only references in published prompts, never sample values from tests."""
    definition = workflow.released_definition
    if not definition:
        return []
    graph = definition.workflow_json or {}
    variables = set()
    for item in [*graph.get("nodes", []), *graph.get("edges", [])]:
        data = item.get("data") or {}
        for field in ("prompt", "greeting", "transition_speech"):
            value = data.get(field)
            if isinstance(value, str):
                variables.update(extract_template_variables(value))
                # Include optional values and explicit initial_context paths too.
                variables.update(
                    match.group(1).removeprefix("initial_context.")
                    for match in re.finditer(TEMPLATE_VAR_PATTERN, value)
                )
    return sorted(name for name in variables if valid_variable(name))


async def require_shareable(workflow: WorkflowModel) -> None:
    definition = workflow.released_definition
    if definition is None:
        raise HTTPException(409, "Publish the agent before sharing it.")
    try:
        resolved = await resolve_model_configuration(
            workflow.organization_id,
            workflow_override=get_workflow_model_override(
                definition.workflow_configurations or {}
            ),
        )
        config = resolved.effective
        if not config.is_realtime and not (config.llm and config.tts and config.stt):
            raise ValueError("Incomplete voice configuration")
        await validate_workflow_model_compatibility(
            workflow.organization_id, config, definition
        )
    except (ValueError, HTTPException) as exc:
        if isinstance(exc, HTTPException) and exc.status_code >= 500:
            raise
        raise HTTPException(
            422,
            "Check the published agent’s voice configuration in Models before sharing.",
        ) from exc


async def allow_share_init(link: EmbedTokenModel) -> bool:
    return await rate_limiter.acquire_token(
        link.organization_id, 10, window_seconds=60, scope_key=f"share:init:{link.id}"
    )


def link_name(link: EmbedTokenModel) -> str:
    settings = link.settings or {}
    return settings.get("name") or settings.get("title") or f"Share link {link.id}"


def legacy_limit_reached(link: EmbedTokenModel) -> bool:
    # Links created by the card preview retain their promised limits.
    return (link.expires_at is not None and link.expires_at <= datetime.now(UTC)) or (
        link.usage_limit is not None and link.usage_count >= link.usage_limit
    )


def share_run_annotations(link: EmbedTokenModel) -> dict:
    return {
        "embed": {
            "source": "share_link",
            "modality": "voice",
            "link_id": link.id,
            "link_name": link_name(link),
            "max_call_seconds": MAX_CALL_SECONDS,
        }
    }


def cap_call_seconds(configured: int, annotations: dict | None) -> int:
    embed = (annotations or {}).get("embed")
    if isinstance(embed, dict) and embed.get("source") in {"share_link", "share_card"}:
        return min(configured, MAX_CALL_SECONDS)
    return configured
