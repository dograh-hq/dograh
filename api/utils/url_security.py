import asyncio
import ipaddress
import socket
from urllib.parse import urlparse

import httpx
import httpx2
from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.errors import BlockedOutboundDestination

_TRANSLATION_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "::ffff:0:0/96",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2002::/16",
        "2001::/32",
    )
)
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def validate_user_configured_service_url(
    url: str,
    *,
    field_name: str,
) -> None:
    """Restrict user-configured service URLs in hosted deployments.

    OSS deployments commonly point model services at localhost or private LAN
    hosts. SaaS deployments must not allow users to make Dograh infrastructure
    connect to private/internal network locations.
    """
    if DEPLOYMENT_MODE == "oss":
        return

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https", "ws", "wss"} or not parsed.hostname:
        raise ValueError(f"{field_name} must be an http, https, ws, or wss URL")

    _public_addresses(parsed.hostname, parsed.port, field_name)


def _public_addresses(
    hostname: str, port: int | None, field_name: str
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if hostname.rstrip(".").lower() == "localhost":
        logger.bind(security_event="blocked_outbound_destination").warning(
            "Blocked outbound request to localhost"
        )
        raise BlockedOutboundDestination(
            f"{field_name} cannot point to localhost in SaaS mode"
        )
    addresses = _resolve_hostname_ips(hostname, port)
    if not addresses or any(_is_blocked_saas_service_ip(ip) for ip in addresses):
        logger.bind(security_event="blocked_outbound_destination").warning(
            "Blocked outbound request to a non-public address"
        )
        raise BlockedOutboundDestination(
            f"{field_name} must resolve to a public IP address in SaaS mode"
        )
    return list(dict.fromkeys(addresses))


def _resolve_hostname_ips(
    hostname: str, port: int | None
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        return [ipaddress.ip_address(hostname)]
    except ValueError:
        pass

    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise ValueError("Could not resolve service URL hostname") from e

    return [ipaddress.ip_address(addr_info[4][0]) for addr_info in addr_infos]


def _is_blocked_saas_service_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    return (
        not ip.is_global
        or ip.is_reserved
        or ip.is_multicast
        or (
            ip.version == 6
            and (ip.is_site_local or any(ip in net for net in _TRANSLATION_NETWORKS))
        )
    )


class EndpointResolutionError(httpx.ConnectError):
    """The configured hostname could not be resolved."""


class OutboundResponseBodyError(ValueError):
    """The endpoint answered, but its body cannot safely be consumed."""

    def __init__(self, message: str, response: httpx.Response):
        super().__init__(message)
        self.status_code = response.status_code


def effective_http_timeout(timeout: float) -> float:
    return timeout if DEPLOYMENT_MODE == "oss" else min(60.0, timeout)


class _PublicHTTPTransport(httpx.AsyncBaseTransport):
    """Resolve the canonical HTTPX host and dial only addresses from that answer."""

    def __init__(self, timeout: float):
        self.timeout = effective_http_timeout(timeout)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            deadline = asyncio.get_running_loop().time() + self.timeout
            async with asyncio.timeout_at(deadline):
                return await self._send(request, deadline)
        except TimeoutError as exc:
            raise httpx.TimeoutException(
                "Outbound request deadline exceeded", request=request
            ) from exc

    async def _send(self, request: httpx.Request, deadline: float) -> httpx.Response:
        url = request.url
        if url.scheme not in {"http", "https"} or not url.raw_host:
            raise ValueError("Expected an absolute HTTP(S) URL")
        hostname = url.raw_host.decode("ascii")
        try:
            addresses = await asyncio.to_thread(
                _public_addresses, hostname, url.port, "URL"
            )
        except ValueError as exc:
            if isinstance(exc.__cause__, socket.gaierror):
                raise EndpointResolutionError(
                    "Could not resolve endpoint", request=request
                ) from exc
            raise
        headers = request.headers.copy()
        headers["Host"] = url.netloc.decode("ascii")
        headers["Accept-Encoding"] = "identity"
        # A fresh pool prevents connection reuse across TLS names sharing an IP.
        async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
            for index, ip in enumerate(addresses):
                timeouts = dict(request.extensions.get("timeout", {}))
                remaining = len(addresses) - index
                if remaining > 1:
                    # httpcore applies the connect timeout separately to TCP and TLS.
                    phases = 2 if url.scheme == "https" else 1
                    budget = (deadline - asyncio.get_running_loop().time()) / (
                        remaining * phases
                    )
                    connect = timeouts.get("connect")
                    timeouts["connect"] = (
                        budget if connect is None else min(connect, budget)
                    )
                pinned = httpx.Request(
                    request.method,
                    url.copy_with(host=str(ip)),
                    headers=headers,
                    stream=request.stream,
                    extensions={
                        **request.extensions,
                        "sni_hostname": hostname,
                        "timeout": timeouts,
                    },
                )
                try:
                    response = await transport.handle_async_request(pinned)
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    if remaining == 1:
                        raise
            try:
                if (
                    response.headers.get("content-encoding", "identity").lower()
                    != "identity"
                ):
                    raise OutboundResponseBodyError(
                        "Endpoint must support uncompressed responses", response
                    )
                body = bytearray()
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise OutboundResponseBodyError(
                            "Endpoint response exceeds 2 MiB", response
                        )
                    body.extend(chunk)
                return httpx.Response(
                    response.status_code, headers=response.headers, content=bytes(body)
                )
            finally:
                await response.aclose()


def user_http_client(*, timeout: float) -> httpx.AsyncClient:
    if DEPLOYMENT_MODE == "oss":
        return httpx.AsyncClient(timeout=timeout)
    return httpx.AsyncClient(
        transport=_PublicHTTPTransport(timeout),
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
    )


async def resolve_mcp_url(url: str) -> list[str] | None:
    """Validate the SDK's canonical host. Only OSS may use unrestricted dialing."""
    if DEPLOYMENT_MODE == "oss":
        return None
    try:
        endpoint = httpx2.URL(url)
    except httpx2.InvalidURL as exc:
        raise ValueError("Invalid MCP server URL") from exc
    if endpoint.scheme not in {"http", "https"} or not endpoint.raw_host:
        raise ValueError("Expected an absolute HTTP(S) MCP server URL")
    if endpoint.port is not None and not 1 <= endpoint.port <= 65535:
        raise ValueError("Invalid MCP server port")
    addresses = await asyncio.to_thread(
        _public_addresses, endpoint.raw_host.decode("ascii"), endpoint.port, "MCP URL"
    )
    return [str(ip) for ip in addresses]


class _PinnedMcpTransport(httpx2.AsyncHTTPTransport):
    """One pool per MCP session. Keep SSE streaming while pinning every dial."""

    def __init__(self, url: str, addresses: list[str]):
        super().__init__(trust_env=False)
        self.endpoint = httpx2.URL(url)
        self.addresses = addresses

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url = request.url
        if (url.scheme, url.netloc) != (self.endpoint.scheme, self.endpoint.netloc):
            raise BlockedOutboundDestination("MCP server origin changed")
        headers = request.headers.copy()
        headers["Host"] = url.netloc.decode("ascii")
        for index, address in enumerate(self.addresses):
            timeouts = dict(request.extensions.get("timeout", {}))
            # Multiple DNS answers share the connection budget. The SSE read
            # timeout remains independent of connection establishment.
            if timeouts.get("connect") is not None:
                timeouts["connect"] /= len(self.addresses)
            pinned = httpx2.Request(
                request.method,
                url.copy_with(host=address),
                headers=headers,
                stream=request.stream,
                extensions={
                    **request.extensions,
                    "sni_hostname": url.raw_host.decode("ascii"),
                    "timeout": timeouts,
                },
            )
            try:
                response = await super().handle_async_request(pinned)
            except (httpx2.ConnectError, httpx2.ConnectTimeout):
                if index == len(self.addresses) - 1:
                    raise
                continue
            # The SDK can follow redirects independently of the client setting.
            if response.has_redirect_location:
                await response.aclose()
                raise BlockedOutboundDestination("MCP server redirects are disabled")
            return response
        raise BlockedOutboundDestination("No public MCP server address")


async def mcp_http_client(
    *, url: str, headers: dict[str, str] | None, timeout: float, read_timeout: float
) -> httpx2.AsyncClient:
    """The MCP v2 SDK takes an httpx2 client and needs unbuffered streams."""
    addresses = await resolve_mcp_url(url)
    timeouts = httpx2.Timeout(effective_http_timeout(timeout), read=read_timeout)
    if addresses is None:
        return httpx2.AsyncClient(
            headers=headers, timeout=timeouts, follow_redirects=True
        )
    return httpx2.AsyncClient(
        headers=headers,
        timeout=timeouts,
        transport=_PinnedMcpTransport(url, addresses),
        trust_env=False,
        follow_redirects=False,
    )
