"""Pure helpers for MCP-category tools: definition validation and
LLM-function-name namespacing. No I/O, no MCP protocol here."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict

from pydantic import ValidationError

from api.schemas.tool import (
    DEFAULT_MCP_SSE_READ_TIMEOUT_SECS,
    DEFAULT_MCP_TIMEOUT_SECS,
    McpToolDefinition,
)
from api.schemas.tool import (
    McpToolConfig as McpToolConfig,
)
from api.services.workflow.workflow_graph import non_ascii_function_name

MAX_FUNCTION_NAME_LENGTH = 64
PROVIDER_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")

DEFAULT_TIMEOUT_SECS = DEFAULT_MCP_TIMEOUT_SECS
DEFAULT_SSE_READ_TIMEOUT_SECS = DEFAULT_MCP_SSE_READ_TIMEOUT_SECS


class McpDefinitionError(ValueError):
    """Raised when an MCP tool definition is structurally invalid."""


def _format_validation_error(error: ValidationError) -> str:
    parts: list[str] = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"])
        parts.append(f"{location}: {item['msg']}")
    return "; ".join(parts)


def validate_mcp_definition(definition: Dict[str, Any]) -> Dict[str, Any]:
    """Validate a ``type: "mcp"`` ToolModel definition and return a
    normalized config dict with defaults applied.

    Raises:
        McpDefinitionError: if the definition is missing required fields
            or uses an unsupported transport.
    """
    if not isinstance(definition, dict) or definition.get("type") != "mcp":
        raise McpDefinitionError("definition.type must be 'mcp'")

    config = definition.get("config")
    if not isinstance(config, dict):
        raise McpDefinitionError("definition.config is required and must be an object")

    try:
        parsed = McpToolDefinition.model_validate(definition)
    except ValidationError as e:
        raise McpDefinitionError(_format_validation_error(e)) from e

    return parsed.config.model_dump(exclude={"discovered_tools"})


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    return slug


def _non_ascii_name(value: str) -> str | None:
    """Name a value with non-ASCII letters, hashing it as the server reports it."""
    hashed_name = non_ascii_function_name(value)
    if hashed_name is None:
        return None
    digest = hashlib.sha256(value.encode()).hexdigest()[:8]
    return f"{hashed_name.rsplit('_', 1)[0]}_{digest}"


def _ascii_slug(value: str) -> str:
    if hashed_name := _non_ascii_name(value):
        return hashed_name
    return _slugify(value)


def _remote_name(value: str) -> str:
    """Namespace the MCP server's own tool name, keeping usable names as they are."""
    if PROVIDER_NAME_RE.fullmatch(value):
        return value
    if hashed_name := _non_ascii_name(value):
        return hashed_name
    digest = hashlib.sha256(value.encode()).hexdigest()[:8]
    slug = _slugify(value)
    return f"{slug}_{digest}" if slug else f"tool_{digest}"


def namespace_function_name(
    tool_name: str, mcp_tool_name: str, *, fallback: str = "server"
) -> str:
    """Build a collision-safe LLM function name: ``mcp__<slug>__<tool>``.

    ``slug`` is derived from the Dograh ToolModel name; if it slugifies to
    empty, ``fallback`` (e.g. first 8 chars of tool_uuid) is used instead.
    ``mcp_tool_name`` is kept as the server reports it when it is already
    ``[A-Za-z0-9_-]``. The result is at most 64 characters, as LLM providers
    require; a hash keeps names that would otherwise collide distinct.
    """
    slug = _ascii_slug(tool_name) or _ascii_slug(fallback) or "server"
    remote = _remote_name(mcp_tool_name)
    name = f"mcp__{slug}__{remote}"
    if len(name) > MAX_FUNCTION_NAME_LENGTH:
        digest = hashlib.sha256(name.encode()).hexdigest()[:8]
        head = name[: MAX_FUNCTION_NAME_LENGTH - 9].rstrip("_")
        name = f"{head}_{digest}"
    return name
