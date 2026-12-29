"""Hosted hostname variables from the initial context. DNS and HTTP are synthetic."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from api.errors import BlockedOutboundDestination
from api.services import tool_management
from api.services.pipecat import pre_call_fetch
from api.services.workflow.destinations import validate_workflow_destinations
from api.services.workflow.initial_context import run_template_context
from api.services.workflow.tools import custom_tool
from api.utils import url_security
from api.utils.template_renderer import render_url_template
from api.utils.url_security import Destination, resolve_destination

PUBLIC = "8.8.8.8"
TENANT_URL = "https://{{initial_context.tenant}}.example-saas.com/api/v3/tickets"


def render(url, domain=None, *, context=None, host_context=...):
    ic = {} if domain is None else {"tenant": domain}
    return render_url_template(
        url,
        context if context is not None else {"initial_context": ic},
        host_context=ic if host_context is ... else host_context,
    )


@pytest.fixture(autouse=True)
def hosted(monkeypatch):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    lookup = Mock(return_value=[PUBLIC])
    answer = SimpleNamespace(addresses=lookup)
    monkeypatch.setattr("dns.resolver.resolve_name", Mock(return_value=answer))
    monkeypatch.setattr(
        "dns.asyncresolver.resolve_name", AsyncMock(return_value=answer)
    )
    return lookup


@pytest.mark.parametrize("domain", ["alpha", "beta-2", "d10", "gamma"])
def test_tenant_subdomains_render(domain):
    assert (
        render(TENANT_URL, domain)
        == f"https://{domain}.example-saas.com/api/v3/tickets"
    )


def test_whole_host_and_path_variables():
    url = "https://{{ initial_context.api_host }}/tickets/{{id}}?q={{q}}"
    rendered = render_url_template(
        url,
        {"id": "7", "q": "a b", "initial_context": {"api_host": "api.acme.com"}},
        host_context={"api_host": "api.acme.com"},
    )
    assert rendered == "https://api.acme.com/tickets/7?q=a%20b"


def test_fixed_hosts_are_unchanged():
    assert render("https://alpha.example-saas.com/a/{{x}}", context={"x": "1"}) == (
        "https://alpha.example-saas.com/a/1"
    )


def test_llm_argument_cannot_supply_a_missing_host_value():
    context = {"tenant": "attacker", "initial_context": {}}
    with pytest.raises(ValueError, match="has no value"):
        render(TENANT_URL, context=context, host_context={})


def test_host_reads_only_host_context():
    context = {
        "tenant": "attacker",
        "initial_context": {"tenant": "attacker"},
    }
    assert render(TENANT_URL, context=context, host_context={"tenant": "alpha"})
    assert "alpha.example-saas.com" in render(
        TENANT_URL, context=context, host_context={"tenant": "alpha"}
    )


async def test_tool_execution_ignores_llm_and_gathered_values_for_host(monkeypatch):
    sent = []

    @asynccontextmanager
    async def client(*, timeout):
        async def request(method, url, **_):
            sent.append(url)
            return httpx.Response(200, json={}, request=httpx.Request(method, url))

        yield SimpleNamespace(request=request)

    monkeypatch.setattr(custom_tool, "user_http_client", client)
    tool = SimpleNamespace(
        name="Create ticket",
        tool_uuid="t-1",
        definition={"config": {"method": "POST", "url": TENANT_URL}},
    )
    await custom_tool.execute_http_tool(
        tool,
        {"tenant": "llm-choice", "subject": "s"},
        call_context_vars={"tenant": "alpha"},
        gathered_context_vars={"tenant": "gathered-choice"},
    )
    assert sent == ["https://alpha.example-saas.com/api/v3/tickets"]

    sent.clear()
    result = await custom_tool.execute_http_tool(
        tool,
        {"tenant": "llm-choice"},
        call_context_vars={},
        gathered_context_vars={"tenant": "gathered-choice"},
    )
    assert sent == [] and result["status"] == "error"


def _pre_call_url(url, call_context):
    _, request_url, _, _ = pre_call_fetch._build_request(
        url=url,
        method="GET",
        body_template=None,
        custom_headers=None,
        render_context=pre_call_fetch._render_context(call_context, 5, 77),
        host_context=call_context,
        workflow_run_id=77,
    )
    return request_url


def test_pre_call_fetch_host_reads_call_context():
    assert _pre_call_url(TENANT_URL, {"tenant": "alpha"}) == (
        "https://alpha.example-saas.com/api/v3/tickets"
    )


@pytest.mark.parametrize("key", ["workflow_run_id", "agent_id"])
def test_pre_call_fetch_host_cannot_read_run_ids(key):
    url = "https://{{initial_context.%s}}.example-saas.com/x" % key
    with pytest.raises(ValueError, match="has no value"):
        _pre_call_url(url, {"tenant": "alpha"})


def test_campaign_column_lookup_is_case_insensitive():
    run = SimpleNamespace(initial_context={"Tenant": "alpha"}, campaign_id=1)
    initial = run_template_context(run)
    rendered = render_url_template(
        TENANT_URL, {"initial_context": initial}, host_context=initial
    )
    assert rendered == "https://alpha.example-saas.com/api/v3/tickets"
    assert _pre_call_url(TENANT_URL, initial) == rendered


@pytest.mark.parametrize("key", ["café", "tenant-id", "Tenant"])
def test_initial_context_keys_match_embed_key_names(key):
    url = "https://{{initial_context.%s}}.example-saas.com/x" % key
    assert render(
        url, context={"initial_context": {key: "alpha"}}, host_context={key: "alpha"}
    ) == ("https://alpha.example-saas.com/x")


@pytest.mark.parametrize(
    "url",
    [
        "https://{{x}}/path",
        "https://{{x}}.example-saas.com/path",
        "https://{{gathered_context.x}}.example-saas.com/path",
        "https://{{initial_context.x | default: evil.com}}.example-saas.com/path",
        "https://{{initial_context.x | fallback:evil.com}}/path",
        "https://{{initial_context}}/path",
        "https://{{initial_context.x}}.example-saas.com:{{initial_context.p}}/path",
        "https://{{initial_context.u}}@{{initial_context.x}}.example-saas.com/path",
        "https://evil.com#{{initial_context.x}}.example-saas.com/path",
    ],
)
async def test_other_host_templates_stay_blocked_before_dns(hosted, url):
    ic = {"x": "alpha", "p": "443", "u": "user"}
    with pytest.raises(ValueError):
        render_url_template(url, {"initial_context": ic, "x": "alpha"}, host_context=ic)
    with pytest.raises(ValueError):
        await resolve_destination(url, Destination.HTTP_TEMPLATE)
    hosted.assert_not_called()


def test_callers_without_host_context_get_no_host_variables():
    with pytest.raises(ValueError, match="not available"):
        render(TENANT_URL, "alpha", host_context=None)


def test_dots_only_add_labels():
    assert render(TENANT_URL, "evil.com").startswith(
        "https://evil.com.example-saas.com/"
    )


@pytest.mark.parametrize(
    "value",
    [
        "evil.com/",
        "evil.com?",
        "evil.com#",
        "a@evil.com",
        "evil.com:80",
        "evil.com\\",
        "under_score",
        "ünicode",
        "a..b",
        "",
        None,
        ["alpha"],
        {"a": 1},
    ],
)
def test_values_cannot_escape_the_hostname(value):
    with pytest.raises(ValueError):
        render(TENANT_URL, value)


async def test_save_time_accepts_initial_context_host_without_dns(hosted):
    assert await resolve_destination(TENANT_URL, Destination.HTTP_TEMPLATE) == []
    await tool_management.validate_tool_destination(
        {"type": "http_api", "config": {"url": TENANT_URL, "method": "POST"}}
    )
    errors = await validate_workflow_destinations(
        {
            "nodes": [
                {
                    "id": "start",
                    "data": {
                        "pre_call_fetch_mode": "always",
                        "pre_call_fetch_url": TENANT_URL,
                    },
                }
            ]
        }
    )
    assert errors == []
    hosted.assert_not_called()


async def test_save_time_still_rejects_other_host_variables():
    with pytest.raises(tool_management.ToolManagementError):
        await tool_management.validate_tool_destination(
            {
                "type": "http_api",
                "config": {"url": "https://{{x}}.a.com/", "method": "GET"},
            }
        )


@pytest.mark.parametrize(
    "value,addresses",
    [
        ("internal", ["10.0.0.1"]),
        ("lan", ["192.168.1.10"]),
        ("metadata", ["169.254.169.254"]),
        ("mixed", [PUBLIC, "10.0.0.1"]),
    ],
)
async def test_rendered_host_is_resolved_and_blocked_at_send_time(
    hosted, value, addresses
):
    url = render(TENANT_URL, value)
    hosted.return_value = addresses
    async with url_security.user_http_client(timeout=1) as client:
        with pytest.raises(BlockedOutboundDestination):
            await client.post(url, json={})


@pytest.mark.parametrize(
    "host", ["10.0.0.1", "127.0.0.1", "localhost", "169.254.169.254"]
)
async def test_private_literal_hosts_blocked_at_send_time(host):
    url = render_url_template(
        "https://{{initial_context.h}}/x",
        {"initial_context": {"h": host}},
        host_context={"h": host},
    )
    async with url_security.user_http_client(timeout=1) as client:
        with pytest.raises(BlockedOutboundDestination):
            await client.get(url)


def test_oss_mode_is_unchanged(monkeypatch):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "oss")
    assert render_url_template("https://{{host}}/p", {"host": "localhost"}) == (
        "https://localhost/p"
    )
