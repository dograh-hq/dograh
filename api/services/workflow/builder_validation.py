"""Validate builder proposals without executing code or persisting a workflow."""

from typing import Any

from loguru import logger
from pydantic import ValidationError

from api.db import db_client
from api.mcp_server.ts_bridge import TsBridgeError, parse_code
from api.services.workflow.destinations import validate_workflow_destinations
from api.services.workflow.dto import ReactFlowDTO
from api.services.workflow.layout import reconcile_positions
from api.services.workflow.lint import lint_workflow, render_spoken
from api.services.workflow.tool_name_validation import (
    validate_workflow_tool_name_collisions,
)
from api.services.workflow.trigger_paths import validate_trigger_paths
from api.services.workflow.workflow_graph import WorkflowGraph


async def preview_workflow_code(
    code: str, organization_id: int, *, tidy: bool = False
) -> dict[str, Any]:
    if len(code) > 100_000:
        return {"valid": False, "error": "Workflow code exceeds 100,000 characters."}
    try:
        parsed = await parse_code(code, tidy=tidy)
    except TsBridgeError as exc:
        # Almost always a broken install (missing packages, old Node), so
        # retrying or editing the workflow cannot fix it. Say what failed.
        logger.error(f"Workflow validator could not run: {exc}")
        return {
            "valid": False,
            "error": (
                f"Workflow validator could not run. {exc.cause} "
                "This is a server problem, not an error in the workflow code."
            ),
        }
    if not parsed.get("ok"):
        return {"valid": False, "errors": parsed.get("errors", [])}
    name = (parsed.get("workflowName") or "").strip()
    if not name or len(name) > 200:
        return {"valid": False, "error": "Provide a workflow name of 1–200 characters."}
    payload = (
        parsed["workflow"] if tidy else reconcile_positions(parsed["workflow"], None)
    )
    try:
        dto = ReactFlowDTO.model_validate(payload)
        WorkflowGraph(dto)
    except (ValueError, ValidationError) as exc:
        return {"valid": False, "error": str(exc)}
    issues = validate_trigger_paths(payload)
    if issues:
        return {"valid": False, "error": "\n".join(issue.message for issue in issues)}
    # Templates the renderer would speak aloud as written, with how to fix each.
    lint_errors, lint_warnings = lint_workflow(payload)
    if lint_errors:
        return {"valid": False, "errors": lint_errors, "warnings": lint_warnings}
    errors = await validate_workflow_tool_name_collisions(payload, organization_id)
    errors.extend(await validate_workflow_destinations(payload))
    if errors:
        return {"valid": False, "errors": errors}

    # Resolve every external reference against this organization before preview/save.
    references: dict[str, set[str]] = {
        key: set()
        for key in ("tool", "document", "credential", "recording", "recording_pk")
    }

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"greeting_recording_id", "transition_speech_recording_id"}:
                    if item:
                        references["recording_pk"].add(str(item))
                    continue
                kind = next(
                    (
                        kind
                        for kind in references
                        if key.endswith(f"{kind}_uuid")
                        or key == f"{kind}_uuids"
                        or (kind == "recording" and key.endswith("recording_id"))
                    ),
                    None,
                )
                if kind and item:
                    references[kind].update(
                        str(v) for v in (item if isinstance(item, list) else [item])
                    )
                else:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(payload)
    catalogs = {
        "tool": (db_client.get_tools_for_organization, "tool_uuid"),
        "document": (db_client.get_documents_for_organization, "document_uuid"),
        "credential": (db_client.get_credentials_for_organization, "credential_uuid"),
        "recording": (db_client.get_recordings, "recording_id"),
        "recording_pk": (db_client.get_recordings, "id"),
    }
    for kind, values in references.items():
        if values:
            fetch, field = catalogs[kind]
            if kind == "document":
                # The list endpoint is paginated. Resolve only references,
                # including older active documents, with tenant-scoped reads.
                available = set()
                for value in values:
                    if await db_client.get_document_by_uuid(
                        value, organization_id=organization_id
                    ):
                        available.add(value)
            else:
                kwargs = {"status": "active"} if kind == "tool" else {}
                available = {
                    str(getattr(row, field))
                    for row in await fetch(organization_id=organization_id, **kwargs)
                }
            if not values <= available:
                return {
                    "valid": False,
                    "error": f"Unknown or unavailable {kind} reference. Use the organization's catalog.",
                }
    return {
        "valid": True,
        "name": name,
        "code": code,
        "workflow": payload,
        "warnings": lint_warnings,
        # Greetings and transition speech as a caller would hear them.
        "rendered": render_spoken(payload),
    }
