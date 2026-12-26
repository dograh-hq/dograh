"""Transport adapters for tenant endpoints outside HTTPX."""

import ipaddress
import socket
from contextlib import AsyncExitStack, asynccontextmanager

import aiohttp
import requests
import websockets
from aiohttp.abc import AbstractResolver, ResolveResult
from urllib3.exceptions import NewConnectionError

from api.errors import BlockedOutboundDestination
from api.utils.url_security import (
    Destination,
    _is_blocked_saas_service_ip,
    hosted,
    parse_destination,
    public_addresses,
    resolve_destination,
    resolve_destination_sync,
)


class _Resolver(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        addresses = await public_addresses(host, target=f"{host}:{port}")
        return [
            ResolveResult(
                hostname=host,
                host=ip,
                port=port,
                family=socket.AF_INET6 if ":" in ip else socket.AF_INET,
                proto=socket.IPPROTO_TCP,
                flags=socket.AI_NUMERICHOST,
            )
            for ip in addresses
        ]

    async def close(self):
        pass


def _socket_factory(addr_info):
    # aiohttp skips its resolver for IP literals. Check the final sockaddr too.
    family, kind, proto, _, sockaddr = addr_info
    if _is_blocked_saas_service_ip(ipaddress.ip_address(sockaddr[0])):
        raise BlockedOutboundDestination("Non-public socket address")
    return socket.socket(family, kind, proto)


async def _check_request(session, context, params):
    parse_destination(str(params.url), Destination.HTTP)


async def _reject_redirect(session, context, params):
    raise BlockedOutboundDestination("Outbound redirects are disabled")


def user_aiohttp_session(**kwargs):
    if not hosted():
        return aiohttp.ClientSession(**kwargs)
    trace = aiohttp.TraceConfig()
    trace.on_request_start.append(_check_request)
    trace.on_request_redirect.append(_reject_redirect)
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(
            resolver=_Resolver(), use_dns_cache=False, socket_factory=_socket_factory
        ),
        trust_env=False,
        trace_configs=[trace],
        **kwargs,
    )


class _DirectConnection(websockets.connect):
    def process_redirect(self, exc):
        # Returning the handshake exception tells websockets to stop.
        return exc


@asynccontextmanager
async def user_websocket(url: str, **kwargs):
    addresses = await resolve_destination(url, Destination.WEBSOCKET)
    if addresses is None:
        async with websockets.connect(url, **kwargs) as ws:
            yield ws
        return
    target = parse_destination(url, Destination.WEBSOCKET)
    port = target.port or (443 if target.scheme == "wss" else 80)
    open_timeout = kwargs.get("open_timeout", 10)
    if len(addresses) > 1 and open_timeout is not None:
        kwargs["open_timeout"] = open_timeout / len(addresses)
    # Only the handshake can be retried. Errors from the caller's session
    # must propagate without reconnecting or replaying an operation.
    async with AsyncExitStack() as stack:
        for index, address in enumerate(addresses):
            try:
                ws = await stack.enter_async_context(
                    _DirectConnection(
                        url, host=address, port=port, proxy=None, **kwargs
                    )
                )
                break
            except OSError:
                if index == len(addresses) - 1:
                    raise
        yield ws


class _PinnedAdapter(requests.adapters.HTTPAdapter):
    """Keep the OTLP exporter's requests interface and per-origin TLS pool."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        super().__init__()

    def send(self, request, **kwargs):
        target = parse_destination(request.url, Destination.HTTP)
        if (target.scheme, target.netloc) != (
            self.endpoint.scheme,
            self.endpoint.netloc,
        ):
            raise BlockedOutboundDestination("Trace exporter origin changed")
        addresses = resolve_destination_sync(
            request.url, Destination.HTTP, "Trace endpoint"
        )
        if not addresses:
            raise BlockedOutboundDestination("No approved trace endpoint")
        timeout = kwargs.get("timeout")
        if isinstance(timeout, (int, float)) and len(addresses) > 1:
            kwargs["timeout"] = (timeout / len(addresses), timeout)
        for index, address in enumerate(addresses):
            pinned = request.copy()
            pinned.url = str(target.copy_with(host=address))
            pinned.headers["Host"] = target.netloc.decode("ascii")
            try:
                return super().send(pinned, **kwargs)
            except requests.ConnectionError as exc:
                # Never repeat a POST after a read or response failure.
                reason = getattr(exc.args[0], "reason", None) if exc.args else None
                if index == len(addresses) - 1 or not (
                    isinstance(exc, requests.ConnectTimeout)
                    or isinstance(reason, NewConnectionError)
                ):
                    raise

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host, options = super().build_connection_pool_key_attributes(
            request, verify, cert
        )
        if self.endpoint.scheme == "https":
            name = self.endpoint.raw_host.decode("ascii")
            options.update(server_hostname=name, assert_hostname=name)
        return host, options


def trace_exporter_options(url):
    if not hosted():
        return {}
    endpoint = parse_destination(url, Destination.HTTP)
    if not hasattr(
        requests.adapters.HTTPAdapter, "build_connection_pool_key_attributes"
    ):
        raise BlockedOutboundDestination("Unsupported trace exporter transport")
    session = requests.Session()
    session.trust_env = False
    session.max_redirects = 0
    session.mount("https://", _PinnedAdapter(endpoint))
    session.mount("http://", _PinnedAdapter(endpoint))
    return {"session": session}
