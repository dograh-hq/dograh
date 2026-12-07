import asyncio
import ipaddress
import socket
from urllib.parse import urlparse

import httpx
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

    hostname = parsed.hostname
    if hostname.lower() == "localhost":
        raise BlockedOutboundDestination(
            f"{field_name} cannot point to localhost in SaaS mode"
        )

    _public_addresses(hostname, parsed.port, field_name)


def _public_addresses(
    hostname: str, port: int | None, field_name: str
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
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
