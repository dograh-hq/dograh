"""Transport adapters for tenant endpoints outside HTTPX."""

import ipaddress
import socket
from contextlib import asynccontextmanager

import aiohttp
import requests
import websockets
from aiohttp.abc import AbstractResolver, ResolveResult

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
        addresses = await public_addresses(host, port)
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
        connection = websockets.connect(url, **kwargs)
    else:
        target = parse_destination(url, Destination.WEBSOCKET)
        # websockets retains the original URI for Host, TLS SNI and verification.
        connection = _DirectConnection(
            url,
            host=addresses[0],
            port=target.port or (443 if target.scheme == "wss" else 80),
            proxy=None,
            **kwargs,
        )
    async with connection as ws:
        yield ws


class _PinnedAdapter(requests.adapters.HTTPAdapter):
    """Keep the OTLP exporter's requests interface and per-origin TLS pool."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        super().__init__()

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host, options = super().build_connection_pool_key_attributes(
            request, verify, cert
        )
        target = parse_destination(request.url, Destination.HTTP)
        if (target.scheme, target.netloc) != (
            self.endpoint.scheme,
            self.endpoint.netloc,
        ):
            raise BlockedOutboundDestination("Trace exporter origin changed")
        name = target.raw_host.decode("ascii")
        addresses = resolve_destination_sync(
            request.url, Destination.HTTP, "Trace endpoint"
        )
        if not addresses:
            raise BlockedOutboundDestination("No approved trace endpoint")
        host["host"] = str(addresses[0])
        request.headers["Host"] = target.netloc.decode("ascii")
        if target.scheme == "https":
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
