import importlib
import re

import pytest

from api.enums import ToolCategory
from api.routes.tool import McpToolConfig as RouteMcpToolConfig
from api.routes.tool import McpToolDefinition as RouteMcpToolDefinition
from api.services.workflow.tools.mcp_tool import (
    McpDefinitionError,
    McpToolConfig,
    McpToolDefinition,
    namespace_function_name,
    validate_mcp_definition,
)

FUNCTION_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def test_mcp_category_exists():
    assert ToolCategory.MCP.value == "mcp"
    assert ToolCategory("mcp") is ToolCategory.MCP


def test_mcp_migration_present_and_chained(monkeypatch):
    mod = importlib.import_module(
        "api.alembic.versions.0a1b2c3d4e5f_add_mcp_in_toolcategory"
    )
    assert mod.revision == "0a1b2c3d4e5f"
    assert mod.down_revision == "4c1f1e3e8ef2"

    calls = []

    def fake_sync_enum_values(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(mod.op, "sync_enum_values", fake_sync_enum_values)

    mod.upgrade()
    mod.downgrade()

    assert len(calls) == 2
    assert calls[0]["enum_name"] == "tool_category"
    assert "mcp" in calls[0]["new_values"]
    assert "mcp" not in calls[1]["new_values"]


def test_route_reuses_shared_mcp_models():
    assert RouteMcpToolConfig is McpToolConfig
    assert RouteMcpToolDefinition is McpToolDefinition


def test_validate_mcp_definition_ok():
    cfg = validate_mcp_definition(
        {
            "schema_version": 1,
            "type": "mcp",
            "config": {
                "transport": "streamable_http",
                "url": "https://acme.example.com/mcp",
                "credential_uuid": "cred-123",
                "tools_filter": ["lookup_patient"],
                "timeout_secs": 30,
                "sse_read_timeout_secs": 300,
            },
        }
    )
    assert cfg["url"] == "https://acme.example.com/mcp"
    assert cfg["transport"] == "streamable_http"
    assert cfg["tools_filter"] == ["lookup_patient"]
    assert cfg["timeout_secs"] == 30
    assert cfg["sse_read_timeout_secs"] == 300
    assert cfg["credential_uuid"] == "cred-123"


def test_validate_mcp_definition_defaults():
    cfg = validate_mcp_definition({"type": "mcp", "config": {"url": "https://x/mcp"}})
    assert cfg["transport"] == "streamable_http"
    assert cfg["tools_filter"] == []
    assert cfg["timeout_secs"] == 30
    assert cfg["sse_read_timeout_secs"] == 300
    assert cfg["credential_uuid"] is None


@pytest.mark.parametrize(
    "definition",
    [
        {"type": "mcp", "config": {}},
        {"type": "mcp", "config": {"url": ""}},
        {"type": "mcp", "config": {"url": "ftp://x"}},
        {"type": "mcp"},
        {"type": "mcp", "config": {"url": "https://x", "transport": "stdio"}},
    ],
)
def test_validate_mcp_definition_rejects(definition):
    with pytest.raises(McpDefinitionError):
        validate_mcp_definition(definition)


def test_validate_mcp_definition_zero_timeout_preserved():
    cfg = validate_mcp_definition(
        {"type": "mcp", "config": {"url": "https://x/mcp", "timeout_secs": 0}}
    )
    assert cfg["timeout_secs"] == 0


def test_namespace_function_name():
    assert (
        namespace_function_name("Acme MCP", "lookup_patient")
        == "mcp__acme_mcp__lookup_patient"
    )
    assert (
        namespace_function_name("", "ping", fallback="abcd1234")
        == "mcp__abcd1234__ping"
    )


def test_namespace_function_name_sanitizes_remote_tool_name():
    name = namespace_function_name("Acme MCP", "ग्राहक_जानकारी")
    assert FUNCTION_NAME_RE.match(name)
    assert name.startswith("mcp__acme_mcp__")


def test_namespace_function_name_sanitizes_dograh_tool_name():
    name = namespace_function_name("स्वास्थ्य सर्वर", "lookup")
    assert FUNCTION_NAME_RE.match(name)
    assert name.endswith("__lookup")
    assert name != namespace_function_name("客户服务", "lookup")


def test_namespace_function_name_fits_provider_length_limit():
    name = namespace_function_name(
        "Acme Patient Records Integration Server",
        "lookup_patient_by_insurance_member_id",
    )
    assert len(name) <= 64
    assert FUNCTION_NAME_RE.match(name)


def test_namespace_function_name_truncation_stays_distinct():
    first = namespace_function_name(
        "Acme Patient Records Integration Server",
        "lookup_patient_by_insurance_member_id",
    )
    second = namespace_function_name(
        "Acme Patient Records Integration Server",
        "lookup_patient_by_insurance_group_id",
    )
    assert first != second
    assert len(first) <= 64 and len(second) <= 64


def test_namespace_function_name_is_deterministic():
    args = ("स्वास्थ्य सर्वर", "lookup")
    assert namespace_function_name(*args) == namespace_function_name(*args)


def test_namespace_function_name_non_ascii_remote_tool_name():
    name = namespace_function_name("Acme MCP", "中文")
    assert FUNCTION_NAME_RE.match(name)


def test_namespace_function_name_remote_tool_name_slugifying_to_empty():
    name = namespace_function_name("Acme MCP", "!!!")
    assert FUNCTION_NAME_RE.match(name)
    assert "__tool_" in name


def test_namespace_function_name_keeps_usable_remote_names():
    for remote in ("get-user", "get_user", "getUser", "Search", "search"):
        assert namespace_function_name("Acme MCP", remote) == f"mcp__acme_mcp__{remote}"


def test_namespace_function_name_distinguishes_similar_remote_names():
    names = [
        namespace_function_name("Acme MCP", remote)
        for remote in ("get-user", "get_user", "getUser", "Search", "search")
    ]
    assert len(set(names)) == len(names)


def test_namespace_function_name_distinguishes_unusable_remote_names():
    first = namespace_function_name("Acme MCP", "get user")
    second = namespace_function_name("Acme MCP", "get.user")
    assert FUNCTION_NAME_RE.match(first)
    assert FUNCTION_NAME_RE.match(second)
    assert first != second


def test_namespace_function_name_distinguishes_non_ascii_remote_names_by_case():
    first = namespace_function_name("Acme MCP", "客户A")
    second = namespace_function_name("Acme MCP", "客户a")
    assert FUNCTION_NAME_RE.match(first)
    assert FUNCTION_NAME_RE.match(second)
    assert first != second


def test_namespace_function_name_distinguishes_non_ascii_dograh_names_by_case():
    first = namespace_function_name("客户A", "lookup")
    second = namespace_function_name("客户a", "lookup")
    assert FUNCTION_NAME_RE.match(first)
    assert FUNCTION_NAME_RE.match(second)
    assert first != second
