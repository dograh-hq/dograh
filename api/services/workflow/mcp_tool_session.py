"""Single unit that knows the MCP protocol + credentials.

Uses the MCP SDK with Dograh’s outbound HTTP policy, builds streamable-HTTP
params from a Dograh credential, exposes namespaced
``FunctionSchema``s, and proxies tool calls. Connection failures degrade
(``available = False``) instead of raising — the call must survive a
dead MCP server.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set

import httpx2
from loguru import logger
from mcp.client.session import ClientSession
from mcp.client.session_group import StreamableHttpParameters
from mcp.client.streamable_http import streamable_http_client
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.services.mcp_service import MCPClient

from api.services.workflow.tools.mcp_tool import namespace_function_name
from api.utils.credential_auth import build_auth_header
from api.utils.url_security import mcp_http_client

if TYPE_CHECKING:
    from api.db.models import ExternalCredentialModel


def build_streamable_http_params(
    *,
    url: str,
    credential: Optional["ExternalCredentialModel"],
    timeout_secs: int,
    sse_read_timeout_secs: int,
) -> StreamableHttpParameters:
    """Build Pipecat/MCP streamable-HTTP params, injecting the auth header
    from an ExternalCredentialModel (reuses the http_api credential path)."""
    headers: Optional[Dict[str, str]] = None
    if credential is not None:
        auth = build_auth_header(credential)
        headers = auth or None
    return StreamableHttpParameters(
        url=url,
        headers=headers,
        timeout=float(timeout_secs),
        sse_read_timeout=float(sse_read_timeout_secs),
    )


class McpToolSession:
    """One live MCP server connection for the duration of a call."""

    def __init__(
        self,
        *,
        tool_uuid: str,
        tool_name: str,
        url: str,
        credential: Optional["ExternalCredentialModel"],
        tools_filter: List[str],
        timeout_secs: int,
        sse_read_timeout_secs: int,
    ) -> None:
        self._tool_uuid = tool_uuid
        self._tool_name = tool_name
        self._url = url
        self._credential = credential
        # An empty list is intentionally treated as "no filter (expose all
        # tools)" — Pipecat's MCPClient applies a filter only when this is a
        # non-empty list, so [] and None are equivalent ("all tools").
        self._tools_filter = tools_filter or None
        self._timeout_secs = timeout_secs
        self._sse_read_timeout_secs = sse_read_timeout_secs

        self._client: httpx2.AsyncClient | None = None
        self._session: ClientSession | None = None
        self._schemas: List[FunctionSchema] = []
        # namespaced LLM name -> original MCP tool name
        self._name_map: Dict[str, str] = {}
        self.available: bool = False
        self._owner_task: asyncio.Task | None = None
        self._ready: asyncio.Future | None = None
        self._stop = asyncio.Event()

    async def start_managed(self) -> None:
        """Keep MCP's task-affine scopes inside one connection owner task."""
        if self._owner_task is None:
            self._stop.clear()
            self._ready = asyncio.get_running_loop().create_future()
            self._owner_task = asyncio.create_task(
                self._own_connection(), name=f"mcp:{self._tool_uuid}"
            )
        try:
            await asyncio.shield(self._ready)
        except BaseException:
            await self.close_managed()
            raise

    async def close_managed(self) -> None:
        task = self._owner_task
        if task is None:
            return
        self._stop.set()
        if not self._ready.done():
            task.cancel()
        # The owner closes in the task that opened the connection, even when
        # the preparation task waiting for it was cancelled.
        await asyncio.gather(task, return_exceptions=True)
        if self._ready.done() and not self._ready.cancelled():
            self._ready.exception()  # Consume a cancelled/failed startup result.
        self._owner_task = None

    async def start(self) -> None:
        """Discovery and live calls both need a task to own the SDK's cancel scopes."""
        await self.start_managed()

    async def close(self) -> None:
        await self.close_managed()

    async def _own_connection(self) -> None:
        try:
            params = build_streamable_http_params(
                url=self._url,
                credential=self._credential,
                timeout_secs=self._timeout_secs,
                sse_read_timeout_secs=self._sse_read_timeout_secs,
            )
            # Pipecat's start() constructs its own unrestricted HTTP client.
            # Supply the transport directly to the SDK for every session instead.
            self._client = await mcp_http_client(
                url=params.url,
                headers=params.headers,
                timeout=params.timeout,
                read_timeout=params.sse_read_timeout,
            )
            async with (
                self._client,
                streamable_http_client(
                    params.url,
                    http_client=self._client,
                    terminate_on_close=params.terminate_on_close,
                ) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                self._session = session
                await self._load_schemas(params, session)
                self.available = True
                self._ready.set_result(None)
                await self._stop.wait()
        except Exception as exc:
            # A failed connection must never take down the call. URLs and SDK
            # exceptions can contain credentials, so log only the failure type.
            logger.warning(
                f"MCP session unavailable for tool {self._tool_uuid} "
                f"({type(exc).__name__}). Call proceeds without these tools."
            )
            if not self._ready.done():
                self._ready.set_result(None)
        except BaseException as exc:
            if not self._ready.done():
                self._ready.set_exception(exc)
            raise
        finally:
            self.available = False
            self._schemas.clear()
            self._name_map.clear()
            self._client = None
            self._session = None

    async def _load_schemas(
        self, params: StreamableHttpParameters, session: ClientSession
    ) -> None:
        # Reuse Pipecat's filtering and schema conversion on the guarded session.
        adapter = MCPClient(params, tools_filter=self._tools_filter)
        tools_schema = await adapter._list_tools_helper(session)

        fallback = self._tool_uuid[:8] if self._tool_uuid else "server"
        for fs in tools_schema.standard_tools:
            ns_name = namespace_function_name(
                self._tool_name, fs.name, fallback=fallback
            )
            self._name_map[ns_name] = fs.name
            self._schemas.append(
                FunctionSchema(
                    name=ns_name,
                    description=fs.description,
                    properties=fs.properties,
                    required=fs.required,
                )
            )
        logger.info(
            f"MCP session ready for tool '{self._tool_name}' "
            f"({self._tool_uuid}): {sorted(self._name_map)}"
        )

    @property
    def call_timeout_secs(self) -> float:
        """Pipecat function-call timeout for this server's tools. Slightly
        longer than the transport read timeout so a slow MCP call surfaces
        as a structured tool error (handled in the handler) rather than a
        hard pipeline timeout."""
        return float(self._sse_read_timeout_secs) + 5.0

    def function_schemas(
        self, allowed_raw_names: Optional[Set[str]] = None
    ) -> List[FunctionSchema]:
        """Return cached FunctionSchemas, optionally filtered by raw MCP tool name.

        ``allowed_raw_names=None`` returns all schemas. An empty set returns none.
        Raw names are the pre-namespace MCP tool names (e.g. ``echo``, not
        ``mcp__slug__echo``).
        """
        if allowed_raw_names is None:
            return list(self._schemas)
        return [
            s for s in self._schemas if self._name_map.get(s.name) in allowed_raw_names
        ]

    def discovered_tools(self) -> List[Dict[str, str]]:
        """Raw MCP tool catalog for UI/cache: ``[{name, description}]``
        using the *raw* server names (not the namespaced LLM names).
        Empty if the session is unavailable."""
        out: List[Dict[str, str]] = []
        for s in self._schemas:
            raw = self._name_map.get(s.name)
            if raw is None:
                continue
            out.append({"name": raw, "description": s.description or ""})
        return out

    async def call(self, namespaced_name: str, arguments: Dict[str, Any]) -> str:
        """Invoke an MCP tool by its namespaced LLM name. Returns a string
        (flattened text content). Raises if the session is unavailable so
        the caller can map it to a structured error for the LLM."""
        if not self.available or self._session is None:
            raise RuntimeError(f"MCP session unavailable for {namespaced_name}")
        original = self._name_map.get(namespaced_name)
        if original is None:
            raise RuntimeError(f"Unknown MCP function {namespaced_name}")
        result = await self._session.call_tool(original, arguments=arguments)
        text = ""
        for content in getattr(result, "content", []) or []:
            if getattr(content, "text", None):
                text += content.text
        return text or "Sorry, the MCP tool returned no content."


async def discover_mcp_tools(
    *,
    url: str,
    credential: Optional["ExternalCredentialModel"],
    timeout_secs: int,
    sse_read_timeout_secs: int,
) -> List[Dict[str, str]]:
    """Open an ephemeral MCP session, list its tools, close it. Returns
    ``[{name, description}]`` (raw names). Never raises — on any connect
    failure returns ``[]``."""
    session = McpToolSession(
        tool_uuid="discover",
        tool_name="discover",
        url=url,
        credential=credential,
        tools_filter=[],
        timeout_secs=timeout_secs,
        sse_read_timeout_secs=sse_read_timeout_secs,
    )
    await session.start()
    try:
        if not session.available:
            return []
        return session.discovered_tools()
    finally:
        await session.close()
