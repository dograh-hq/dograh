"""Drift guards between authoring bootstraps and the live tool surfaces.

`api/mcp_server/instructions.py` supplies guidance for MCP hosts to consume.
It is *not* the authoritative description of the tools —
names, signatures, and per-tool error codes reach the model dynamically
via `tools/list`, derived from each tool's own function signature and
docstring. These tests fail on the two classic drift modes:

1. The guide references a tool that is no longer registered (renamed or
   removed) — the model would be told to call something that 404s.
2. A tool returns an `error_code` that is absent from the description it
   ships via `tools/list` — the model can't learn to recover from it.

Keep the guide about orchestration (call order, hard constraints) and let
the tools describe themselves.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from api.mcp_server import instructions as instructions_module
from api.mcp_server.server import mcp
from api.mcp_server.tools import create_workflow as create_workflow_module
from api.mcp_server.tools import save_workflow as save_workflow_module
from api.mcp_server.tools import tool_creation as tool_creation_module
from api.services import tool_management as tool_management_module
from api.services.workflow.authoring import authoring_stage
from api.services.workflow.authoring.contracts import AuthoringStage
from api.services.workflow.builder import BUILDER_TOOLS
from api.services.workflow.builder_runtime import registry
from api.services.workflow.builder_runtime.agent import (
    LOCAL_TOOLS,
    builder_instructions,
)
from api.services.workflow.builder_runtime.prompt import toolkit_howto

# Every registered MCP tool name starts with one of these verbs. A
# backticked snake_case token in the guide whose leading word is a verb is
# treated as a tool reference; field/reference names like `tool_refs`,
# `credential_ref`, or `pre_call_fetch` don't start with a verb and are
# correctly ignored. Extend this only when a new tool introduces a new
# leading verb (a missing verb under-checks, it never false-fails).
_TOOL_VERB_PREFIXES = frozenset(
    {
        "search",
        "read",
        "list",
        "get",
        "save",
        "create",
        "update",
        "delete",
        "add",
        "remove",
        "set",
        "ask",
        "propose",
        "submit",
        "request",
    }
)

# A backtick immediately followed by a snake_case identifier (>= 1
# underscore). Anchoring on the opening backtick captures the leading
# identifier of a code span whether it is bare (`read_doc`) or a call
# (`read_doc(path)`), while skipping DSL constructs like `wf.edge` or
# `new Workflow` whose first char after the backtick isn't `[a-z_]`.
_BACKTICKED_SNAKE_RE = re.compile(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)")

# Error codes are emitted as the first string arg to `_error_result(...)`.
_ERROR_RESULT_LITERAL_RE = re.compile(r'_error_result\(\s*"([a-z_]+)"')
# `parse_error` / `validation_error` are picked by a `code_key` ternary
# rather than passed as a literal to `_error_result`, so match them too.
_CODE_KEY_LITERAL_RE = re.compile(r'"(parse_error|validation_error)"')


def _referenced_tool_names(text: str) -> set[str]:
    return {
        token
        for token in _BACKTICKED_SNAKE_RE.findall(text)
        if token.split("_", 1)[0] in _TOOL_VERB_PREFIXES
    }


# Some tools surface a service-layer failure by re-raising the code off an
# exception -- `_error_result(e.error_code, ...)` -- so the literal never
# appears in the MCP module and the regexes above cannot see it. For those,
# name the service functions on the tool's call path and the codes they raise
# are collected from there too. Without this, `create_tool` shipped
# `destination_not_found` to the model with no description of it.
_SERVICE_ERROR_SOURCES: dict[str, tuple[object, frozenset[str]]] = {
    "create_tool": (
        tool_management_module,
        frozenset({"create_tool_for_user", "validate_tool_references"}),
    ),
}


def _returned_error_codes(module) -> set[str]:
    source = Path(module.__file__).read_text(encoding="utf-8")
    return set(_ERROR_RESULT_LITERAL_RE.findall(source)) | set(
        _CODE_KEY_LITERAL_RE.findall(source)
    )


def _service_error_codes(tool_name: str) -> set[str]:
    """Error codes raised by the service functions a tool delegates to."""
    entry = _SERVICE_ERROR_SOURCES.get(tool_name)
    if entry is None:
        return set()
    module, function_names = entry

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    found: set[str] = set()
    seen_functions: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name not in function_names:
            continue
        seen_functions.add(node.name)
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.Raise)
                and isinstance(inner.exc, ast.Call)
                and getattr(inner.exc.func, "id", "") == "ToolManagementError"
                and inner.exc.args
                and isinstance(inner.exc.args[0], ast.Constant)
            ):
                found.add(inner.exc.args[0].value)

    missing = sorted(function_names - seen_functions)
    assert not missing, (
        f"_SERVICE_ERROR_SOURCES[{tool_name!r}] names functions that no longer "
        f"exist in {module.__name__}: {missing}. Update the mapping."
    )
    return found


@pytest.mark.asyncio
async def test_guide_only_references_registered_tools():
    registered = {tool.name for tool in await mcp.list_tools()}
    referenced = _referenced_tool_names(instructions_module.DOGRAH_MCP_INSTRUCTIONS)
    for stage in AuthoringStage:
        referenced |= _referenced_tool_names(authoring_stage(stage)["instructions"])
        referenced |= _referenced_tool_names(
            authoring_stage(stage, iteration=True)["instructions"]
        )

    assert referenced, "no tool references extracted — the regex likely broke"
    unknown = sorted(referenced - registered)
    assert not unknown, (
        f"instructions.py references tools that are not registered: {unknown}. "
        f"Rename/remove the reference or register the tool. "
        f"Registered tools: {sorted(registered)}."
    )


@pytest.mark.asyncio
async def test_builder_guide_only_references_available_tools():
    tools = await mcp.list_tools()
    registered = {tool.name for tool in tools}
    specs = [tool.to_mcp_tool().model_dump(by_alias=True) for tool in tools]
    # Everything the builder may relay is a registered tool, and every local
    # tool the registry names has an implementation.
    assert registry.relayed_tool_names() == BUILDER_TOOLS
    assert BUILDER_TOOLS <= registered
    for pack in registry.PACKS:
        for tool in pack.tools:
            assert (tool.name in LOCAL_TOOLS) == (tool.source == "local"), tool.name
    # A deployment with every tool registered offers every pack.
    assert registry.available_packs(registered) == list(registry.PACKS)

    def always(holder: str) -> set[str]:
        return {
            tool.name
            for name in registry.always_loaded(holder)
            for tool in registry.pack_tools(name, registered)
        }

    # A system prompt is read before anything loads, so it may name only the
    # tools its specialist always has. None names another specialist's tools.
    for item in registry.SPECIALISTS:
        referenced = _referenced_tool_names(builder_instructions(specs, item.name))
        assert referenced, item.name
        assert not referenced - always(item.name), (
            item.name,
            referenced - always(item.name),
        )
    # A toolkit's instructions are read by the specialist that loads it. They
    # may name the toolkit's own tools and the ones that specialist always has.
    for item in registry.SPECIALISTS:
        for name in item.toolkits:
            own = {tool.name for tool in registry.pack_tools(name, registered)}
            referenced = _referenced_tool_names(toolkit_howto(name, item.name))
            assert referenced, name
            allowed = own | always(item.name)
            assert not referenced - allowed, (name, referenced - allowed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, module",
    [
        ("save_workflow", save_workflow_module),
        ("create_workflow", create_workflow_module),
        ("create_tool", tool_creation_module),
    ],
)
async def test_tool_documents_every_error_code_it_returns(tool_name, module):
    descriptions = {
        tool.name: tool.description or "" for tool in await mcp.list_tools()
    }
    description = descriptions[tool_name]
    returned = _returned_error_codes(module) | _service_error_codes(tool_name)

    assert returned, f"no error codes detected in {tool_name} source — regex broke"
    undocumented = sorted(code for code in returned if code not in description)
    assert not undocumented, (
        f"{tool_name} returns error_code(s) {undocumented} absent from the description "
        f"shipped via tools/list. Document them in the {tool_name} docstring."
    )
