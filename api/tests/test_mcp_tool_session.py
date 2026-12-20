import asyncio
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import httpx2
import pytest

from api.services.workflow.mcp_tool_session import (
    McpToolSession,
    build_streamable_http_params,
    discover_mcp_tools,
)
from api.tests.support.mcp_mock_server import running_mcp_server
from api.utils import url_security


@pytest.mark.asyncio
async def test_mock_server_starts_and_serves():
    async with running_mcp_server() as base_url:
        async with httpx.AsyncClient() as client:
            resp = await client.get(base_url, timeout=5.0)
        assert resp.status_code in (400, 404, 405, 406)


def test_build_streamable_http_params_with_credential():
    cred = MagicMock()
    cred.credential_type = "bearer_token"
    cred.credential_data = {"token": "abc"}
    params = build_streamable_http_params(
        url="https://acme.example.com/mcp",
        credential=cred,
        timeout_secs=30,
        sse_read_timeout_secs=300,
    )
    assert params.url == "https://acme.example.com/mcp"
    assert params.headers == {"Authorization": "Bearer abc"}
    assert params.timeout == 30.0
    assert params.sse_read_timeout == 300.0


def test_build_streamable_http_params_no_credential():
    params = build_streamable_http_params(
        url="https://acme.example.com/mcp",
        credential=None,
        timeout_secs=10,
        sse_read_timeout_secs=20,
    )
    assert params.headers is None or params.headers == {}


def _session(url):
    return McpToolSession(
        tool_uuid="saved-tool",
        tool_name="Example",
        url=url,
        credential=None,
        tools_filter=[],
        timeout_secs=2,
        sse_read_timeout_secs=5,
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/mcp",
        "http://127.0.0.1/mcp",
        "http://[::1]/mcp",
        "http://169.254.169.254/mcp",
        "http://[fd00:ec2::254]/mcp",
        "http://10.0.0.2/mcp",
        "https://internal.example/mcp",
        "https://8.8.8.8:65536/mcp",
        "https:///mcp",
    ],
)
async def test_hosted_mcp_blocks_discovery_and_saved_sessions_before_http(
    monkeypatch, url
):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        "dns.asyncresolver.resolve_name",
        AsyncMock(return_value=Mock(addresses=lambda: ["192.168.0.1"])),
    )
    send = AsyncMock(side_effect=AssertionError("unexpected HTTP request"))
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    assert (
        await discover_mcp_tools(
            url=url, credential=None, timeout_secs=2, sse_read_timeout_secs=5
        )
        == []
    )
    session = _session(url)
    await session.start_managed()
    try:
        assert not session.available
        assert not session.function_schemas()
    finally:
        await session.close_managed()
    send.assert_not_awaited()


async def test_hosted_mcp_pins_whole_session_and_rechecks_next_session(monkeypatch):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    lookup = AsyncMock(
        side_effect=[
            Mock(addresses=lambda: ["8.8.8.8"]),
            Mock(addresses=lambda: ["127.0.0.1"]),
        ]
    )
    monkeypatch.setattr("dns.asyncresolver.resolve_name", lookup)
    original_send = httpx2.AsyncHTTPTransport.handle_async_request
    requests = []
    async with running_mcp_server() as mock_url:

        async def send(transport, request):
            requests.append(request)
            # Exercise a real MCP exchange with only the final socket redirected
            # to our test server. Never dial the synthetic public address.
            return await original_send(
                transport,
                httpx2.Request(
                    request.method,
                    mock_url,
                    headers=request.headers,
                    stream=request.stream,
                    extensions=request.extensions,
                ),
            )

        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
        url = "https://server.example:8443/mcp?q=1"
        session = _session(url)
        await session.start_managed()
        try:
            assert session.available
            assert "echo:hi" in await session.call("mcp__example__echo", {"text": "hi"})
        finally:
            await session.close_managed()
        lookup.assert_awaited_once_with(
            "server.example", lifetime=url_security._DNS_TIMEOUT, search=False
        )
        assert len(requests) >= 3
        for request in requests:
            assert request.url.host == "8.8.8.8"
            assert request.url.port == 8443
            assert request.url.raw_path == b"/mcp?q=1"
            assert request.headers["Host"] == "server.example:8443"
            assert request.extensions["sni_hostname"] == "server.example"

        before = len(requests)
        assert (
            await discover_mcp_tools(
                url=url, credential=None, timeout_secs=2, sse_read_timeout_secs=5
            )
            == []
        )
        assert lookup.call_count == 2
        assert len(requests) == before


async def test_hosted_mcp_rejects_redirect_before_sdk_follows_it(monkeypatch):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    response = httpx2.Response(
        307, headers={"location": "/another-path"}, stream=httpx2.ByteStream(b"")
    )
    send = AsyncMock(return_value=response)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    assert (
        await discover_mcp_tools(
            url="https://8.8.8.8/mcp",
            credential=None,
            timeout_secs=2,
            sse_read_timeout_secs=5,
        )
        == []
    )
    send.assert_awaited_once()
    assert response.is_closed


async def test_mcp_fallback_uses_only_approved_addresses_and_original_host(monkeypatch):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    addresses = ["2606:4700:4700::1111", "8.8.8.8"]
    monkeypatch.setattr(
        "dns.asyncresolver.resolve_name",
        AsyncMock(return_value=Mock(addresses=lambda: addresses)),
    )
    send = AsyncMock(
        side_effect=[
            httpx2.ConnectTimeout("unavailable"),
            httpx2.Response(200, stream=httpx2.ByteStream(b"ok")),
        ]
    )
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    url = "https://server.example/mcp"
    async with await url_security.mcp_http_client(
        url=url, headers={"Host": "other.example"}, timeout=10, read_timeout=300
    ) as client:
        assert not client.trust_env
        assert (await client.get(url)).text == "ok"
    requests = [call.args[0] for call in send.await_args_list]
    assert [request.url.host for request in requests] == addresses
    for request in requests:
        assert request.headers["Host"] == "server.example"
        assert request.extensions["timeout"]["connect"] == 5
        assert request.extensions["timeout"]["read"] == 300


async def test_cancelling_mcp_start_releases_owner(monkeypatch):
    started = asyncio.Event()

    async def waiting_client(**kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(
        "api.services.workflow.mcp_tool_session.mcp_http_client", waiting_client
    )
    session = _session("https://server.example/mcp")
    task = asyncio.create_task(session.start())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session._owner_task is None
    assert not session.available


@pytest.mark.asyncio
async def test_session_start_passes_auth_header_to_real_server():
    cred = MagicMock()
    cred.credential_type = "bearer_token"
    cred.credential_data = {"token": "abc"}

    async with running_mcp_server(
        required_headers={"Authorization": "Bearer abc"}
    ) as base_url:
        session = McpToolSession(
            tool_uuid="uuid-auth-ok",
            tool_name="Secure MCP",
            url=base_url,
            credential=cred,
            tools_filter=[],
            timeout_secs=10,
            sse_read_timeout_secs=20,
        )
        await session.start()
        try:
            assert session.available is True
            names = sorted(s.name for s in session.function_schemas())
            assert names == ["mcp__secure_mcp__add", "mcp__secure_mcp__echo"]
            result = await session.call("mcp__secure_mcp__echo", {"text": "hi"})
            assert "echo:hi" in result
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_session_auth_failure_degrades_not_raises():
    async with running_mcp_server(
        required_headers={"Authorization": "Bearer abc"}
    ) as base_url:
        session = McpToolSession(
            tool_uuid="uuid-auth-fail",
            tool_name="Secure MCP",
            url=base_url,
            credential=None,
            tools_filter=[],
            timeout_secs=2,
            sse_read_timeout_secs=2,
        )
        await session.start()  # must degrade instead of raising on 401
        try:
            assert session.available is False
            assert session.function_schemas() == []
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_session_start_lists_and_calls_real_server():
    async with running_mcp_server() as base_url:
        session = McpToolSession(
            tool_uuid="uuid-1234abcd",
            tool_name="Acme MCP",
            url=base_url,
            credential=None,
            tools_filter=[],
            timeout_secs=10,
            sse_read_timeout_secs=20,
        )
        await session.start()
        try:
            assert session.available is True
            schemas = session.function_schemas()
            names = sorted(s.name for s in schemas)
            assert names == ["mcp__acme_mcp__add", "mcp__acme_mcp__echo"]
            result = await session.call("mcp__acme_mcp__echo", {"text": "hi"})
            assert "echo:hi" in result
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_session_tools_filter_applied():
    async with running_mcp_server() as base_url:
        session = McpToolSession(
            tool_uuid="uuid-1234abcd",
            tool_name="Acme MCP",
            url=base_url,
            credential=None,
            tools_filter=["echo"],
            timeout_secs=10,
            sse_read_timeout_secs=20,
        )
        await session.start()
        try:
            names = sorted(s.name for s in session.function_schemas())
            assert names == ["mcp__acme_mcp__echo"]
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_session_unreachable_degrades_not_raises():
    session = McpToolSession(
        tool_uuid="uuid-1234abcd",
        tool_name="Acme MCP",
        url="http://127.0.0.1:1/mcp",
        credential=None,
        tools_filter=[],
        timeout_secs=2,
        sse_read_timeout_secs=2,
    )
    await session.start()  # must NOT raise
    assert session.available is False
    assert session.function_schemas() == []
    await session.close()


@pytest.mark.asyncio
async def test_call_on_unavailable_session_raises():
    session = McpToolSession(
        tool_uuid="uuid-1234abcd",
        tool_name="Acme MCP",
        url="http://127.0.0.1:1/mcp",
        credential=None,
        tools_filter=[],
        timeout_secs=2,
        sse_read_timeout_secs=2,
    )
    await session.start()
    with pytest.raises(RuntimeError):
        await session.call("mcp__acme_mcp__echo", {"text": "x"})
    await session.close()


@pytest.mark.asyncio
async def test_call_unknown_function_raises():
    async with running_mcp_server() as base_url:
        session = McpToolSession(
            tool_uuid="uuid-1234abcd",
            tool_name="Acme MCP",
            url=base_url,
            credential=None,
            tools_filter=[],
            timeout_secs=10,
            sse_read_timeout_secs=10,
        )
        await session.start()
        try:
            with pytest.raises(RuntimeError):
                await session.call("mcp__acme_mcp__does_not_exist", {})
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_function_schemas_filter_by_raw_name():
    async with running_mcp_server() as base_url:
        session = McpToolSession(
            tool_uuid="t-filter",
            tool_name="Mock MCP",
            url=base_url,
            credential=None,
            tools_filter=[],
            timeout_secs=10,
            sse_read_timeout_secs=10,
        )
        await session.start()
        try:
            # No arg = all (backward compatible)
            all_names = sorted(s.name for s in session.function_schemas())
            assert all_names == ["mcp__mock_mcp__add", "mcp__mock_mcp__echo"]

            # Allow only raw "echo"
            only_echo = session.function_schemas(allowed_raw_names={"echo"})
            assert [s.name for s in only_echo] == ["mcp__mock_mcp__echo"]

            # Empty set = none (default-none semantics)
            assert session.function_schemas(allowed_raw_names=set()) == []

            # Unknown raw name = skipped (pure intersection)
            assert session.function_schemas(allowed_raw_names={"nope"}) == []
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_discover_mcp_tools_success():
    async with running_mcp_server() as base_url:
        tools = await discover_mcp_tools(
            url=base_url,
            credential=None,
            timeout_secs=10,
            sse_read_timeout_secs=10,
        )
    names = sorted(t["name"] for t in tools)
    assert names == ["add", "echo"]
    by_name = {t["name"]: t for t in tools}
    assert by_name["echo"]["description"]  # non-empty description
    assert set(by_name["echo"]) == {"name", "description"}


@pytest.mark.asyncio
async def test_discover_mcp_tools_server_down_returns_empty():
    # Unroutable port, short timeouts: must degrade to [] (never raise).
    tools = await discover_mcp_tools(
        url="http://127.0.0.1:1/mcp",
        credential=None,
        timeout_secs=1,
        sse_read_timeout_secs=1,
    )
    assert tools == []


def test_agent_node_data_carries_mcp_tool_filters():
    from api.services.workflow.dto import AgentNodeData, NodeType
    from api.services.workflow.workflow_graph import Node

    data = AgentNodeData(
        name="N1",
        tool_uuids=["tu-1"],
        mcp_tool_filters={"tu-1": ["echo"]},
    )
    assert data.mcp_tool_filters == {"tu-1": ["echo"]}

    node = Node("n1", NodeType.agentNode, data)
    assert node.mcp_tool_filters == {"tu-1": ["echo"]}

    # Absent field defaults to None (backward compatible)
    data2 = AgentNodeData(name="N2")
    assert data2.mcp_tool_filters is None
    assert Node("n2", NodeType.agentNode, data2).mcp_tool_filters is None
