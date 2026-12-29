"""Outbound destination policy for customer-supplied URLs.

Configuration checks give early feedback. Each guarded transport must enforce
the policy independently on the final request and own its DNS result.
"""

import asyncio
import hashlib
import ipaddress
import re
from enum import Enum

import dns.asyncresolver
import dns.resolver
import httpx
import httpx2
from dns.exception import DNSException
from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.errors import BlockedOutboundDestination, BlockedOutboundHeader
from api.utils.request_actor import actor_fields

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


class Destination(Enum):
    """Select the allowed URL syntax before any DNS lookup."""

    HTTP = "http"
    HTTP_TEMPLATE = "http_template"
    MCP = "mcp"
    MODEL = "model"
    WEBSOCKET = "websocket"


_DNS_TIMEOUT = 5.0


def hosted() -> bool:
    return DEPLOYMENT_MODE != "oss"


# A hostname may be templated only from the call's initial context, which is
# fixed when the call starts. LLM arguments and gathered values never choose
# the host. No filters or fallbacks: the host is a plain context read.
_HOST_PLACEHOLDER = re.compile(r"\{\{\s*initial_context(?:\.[A-Za-z0-9_-]+)+\s*\}\}")
_HOST_PLACEHOLDER_MASK = "tenant"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def template_authority(value: str) -> str:
    return value.partition("://")[2].split("/", 1)[0].split("?", 1)[0]


def has_templated_host(value: str) -> bool:
    authority = template_authority(value)
    return "{" in authority or "}" in authority


def is_plain_rendered_host(url: httpx.URL) -> bool:
    """A rendered host must be an IP literal or ordinary DNS labels. The
    dialing transport still resolves it and requires public addresses."""
    host = url.raw_host.decode("ascii").lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return bool(host) and all(_DNS_LABEL.fullmatch(lab) for lab in host.split("."))


def parse_destination(
    value: str | httpx.URL | httpx2.URL, purpose: Destination, field_name: str = "URL"
) -> httpx.URL | httpx2.URL:
    """Parse with the dialing client's parser. Never send a template to DNS."""
    invalid = f"Invalid {field_name} destination"
    if isinstance(value, str):
        if "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise BlockedOutboundDestination(invalid)
        if purpose is Destination.HTTP_TEMPLATE:
            authority = template_authority(value)
            if "{" in authority or "}" in authority:
                # Mask initial_context reads with a valid label so the rest of
                # the URL is checked as usual. A placeholder in the port or
                # userinfo still fails below; any other variable fails here.
                masked = _HOST_PLACEHOLDER.sub(_HOST_PLACEHOLDER_MASK, authority)
                if "{" in masked or "}" in masked:
                    raise BlockedOutboundDestination(
                        f"{field_name} requires a fixed hostname resolving to a "
                        "public IP address, or hostname variables from "
                        "initial_context only"
                    )
                scheme, _, rest = value.partition("://")
                value = f"{scheme}://{masked}{rest[len(authority) :]}"
            # Fallback values may contain '?' or '#'. They are percent-encoded
            # by the renderer and must not become URL delimiters here.
            value = re.sub(r"\{\{[^{}]*\}\}", "_", value)
        parser = httpx2.URL if purpose is Destination.MCP else httpx.URL
        try:
            url = parser(value)
        except (httpx.InvalidURL, httpx2.InvalidURL, ValueError) as exc:
            raise BlockedOutboundDestination(invalid) from exc
    elif isinstance(value, (httpx.URL, httpx2.URL)):
        url = value
    else:
        raise BlockedOutboundDestination(invalid)

    schemes = {"http", "https"}
    if purpose is Destination.MODEL:
        schemes.update(("ws", "wss"))
        # Model connection settings are public. Provider parameters such as
        # Azure api_version are supplied separately by the SDK.
        if url.query:
            raise BlockedOutboundDestination(invalid)
    elif purpose is Destination.WEBSOCKET:
        schemes = {"ws", "wss"}
    if url.scheme not in schemes or not url.raw_host:
        if purpose is Destination.MODEL:
            raise BlockedOutboundDestination(
                f"{field_name} must be an http, https, ws, or wss URL"
            )
        raise BlockedOutboundDestination(invalid)
    if (
        url.userinfo
        or url.fragment
        or (url.port is not None and not 1 <= url.port <= 65535)
        or any(c in url.raw_host for c in b"%{}\\")
        or (
            purpose is not Destination.HTTP_TEMPLATE
            and isinstance(value, str)
            and "{{" in value
        )
    ):
        raise BlockedOutboundDestination(invalid)
    return url


def resolve_destination_sync(
    value: str, purpose: Destination, field_name: str = "URL"
) -> list[str] | None:
    """Bound synchronous SDK and exporter lookups using the same resolver."""
    if not hosted():
        return None
    url = parse_destination(value, purpose, field_name)
    hostname = url.raw_host.decode("ascii")
    target = _log_target(url)
    literal = _literal(hostname, field_name, target)
    if literal is not None:
        return _public_addresses([literal], field_name, target)
    try:
        answer = dns.resolver.resolve_name(
            hostname, lifetime=_DNS_TIMEOUT, search=False
        )
    except (DNSException, OSError) as exc:
        raise DestinationResolutionError(
            "Could not resolve service URL hostname"
        ) from exc
    return _public_addresses(answer.addresses(), field_name, target)


class DestinationResolutionError(ValueError):
    """A name failed to resolve, distinct from a prohibited address."""


def validate_user_configured_service_url(url: str, *, field_name: str) -> None:
    """Compatibility entry point for model factories and credential checks."""
    resolve_destination_sync(url, Destination.MODEL, field_name)


async def resolve_destination(
    value: str | httpx.URL | httpx2.URL, purpose: Destination, field_name: str = "URL"
) -> list[str] | None:
    """Return approved dial addresses. Only OSS permits unrestricted dialing."""
    if not hosted():
        return None
    url = parse_destination(value, purpose, field_name)
    if (
        purpose is Destination.HTTP_TEMPLATE
        and isinstance(value, str)
        and has_templated_host(value)
    ):
        # The host comes from each call's initial context, so there is no name
        # to look up now. The dialing transport resolves the rendered host and
        # requires public addresses on every request.
        return []
    return await public_addresses(
        url.raw_host.decode("ascii"), field_name, _log_target(url)
    )


async def public_addresses(
    hostname: str, field_name: str = "URL", target: str | None = None
) -> list[str]:
    """Cancel DNS I/O at the deadline, without occupying a getaddrinfo worker."""
    target = target or hostname
    literal = _literal(hostname, field_name, target)
    if literal is not None:
        return _public_addresses([literal], field_name, target)
    try:
        async with asyncio.timeout(_DNS_TIMEOUT):
            answer = await dns.asyncresolver.resolve_name(
                hostname, lifetime=_DNS_TIMEOUT, search=False
            )
    except (DNSException, OSError) as exc:
        raise DestinationResolutionError(
            "Could not resolve service URL hostname"
        ) from exc
    return _public_addresses(answer.addresses(), field_name, target)


def _log_target(url: httpx.URL | httpx2.URL) -> str:
    """Host, port and a digest of the path: tells attempts apart without logging
    a path or query that may carry a credential."""
    port = url.port or {"http": 80, "ws": 80}.get(url.scheme, 443)
    digest = hashlib.sha256(url.raw_path.partition(b"?")[0]).hexdigest()[:8]
    return f"{url.raw_host.decode('ascii')}:{port}#{digest}"


def _log_refusal(target: str) -> None:
    logger.bind(
        security_event="blocked_outbound_destination",
        refused_target=target,
        **actor_fields(),
    ).warning("Blocked outbound request to a non-public address")


def _literal(hostname: str, field_name: str, target: str) -> str | None:
    if hostname.rstrip(".").lower() == "localhost":
        _log_refusal(target)
        raise BlockedOutboundDestination(
            f"{field_name} cannot point to localhost in SaaS mode"
        )
    try:
        return str(ipaddress.ip_address(hostname))
    except ValueError:
        return None


def _public_addresses(answers, field_name: str, target: str) -> list[str]:
    addresses = list(dict.fromkeys(answers))
    if not addresses or any(
        _is_blocked_saas_service_ip(ipaddress.ip_address(ip)) for ip in addresses
    ):
        _log_refusal(target)
        raise BlockedOutboundDestination(
            f"{field_name} must resolve to a public IP address in SaaS mode"
        )
    return addresses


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
    return timeout if not hosted() else min(60.0, timeout)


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
        try:
            addresses = await resolve_destination(url, Destination.HTTP)
            if not addresses:
                raise BlockedOutboundDestination("No approved address")
            hostname = url.raw_host.decode("ascii")
        except DestinationResolutionError as exc:
            raise EndpointResolutionError(
                "Could not resolve endpoint", request=request
            ) from exc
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
    if not hosted():
        return httpx.AsyncClient(timeout=timeout)
    return httpx.AsyncClient(
        transport=_PublicHTTPTransport(timeout),
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
    )


def validate_outbound_headers(headers) -> None:
    """The HTTP client owns framing and routing, including any credential headers."""
    if not hosted():
        return
    reserved = {
        "host",
        "connection",
        "content-length",
        "transfer-encoding",
        "proxy-authorization",
        "proxy-connection",
        "upgrade",
        "te",
        "trailer",
    }
    if any(key.strip().lower() in reserved for key in (headers or {})):
        raise BlockedOutboundHeader("Unsupported outbound routing or framing header")


def pinned_requests(request, endpoint, addresses):
    """Preserve HTTP authority and TLS identity while dialing numeric addresses."""
    url = request.url
    if (url.scheme, url.netloc) != (endpoint.scheme, endpoint.netloc):
        raise BlockedOutboundDestination("Outbound origin changed")
    headers = request.headers.copy()
    headers["Host"] = url.netloc.decode("ascii")
    for address in addresses:
        timeouts = dict(request.extensions.get("timeout", {}))
        if timeouts.get("connect") is not None:
            timeouts["connect"] /= len(addresses)
        yield type(request)(
            request.method,
            url.copy_with(host=str(address)),
            headers=headers,
            stream=request.stream,
            extensions={
                **request.extensions,
                "sni_hostname": url.raw_host.decode("ascii"),
                "timeout": timeouts,
            },
        )


class _PinnedStreamMixin:
    """Isolate one streaming pool per origin, across both HTTPX SDK versions."""

    def __init__(self, endpoint, addresses=None):
        super().__init__(trust_env=False)
        self.endpoint = endpoint
        self.addresses = addresses

    async def handle_async_request(self, request):
        addresses = self.addresses or await resolve_destination(
            self.endpoint, Destination.HTTP
        )
        if not addresses:
            raise BlockedOutboundDestination("No approved address")
        for index, pinned in enumerate(
            pinned_requests(request, self.endpoint, addresses)
        ):
            try:
                response = await super().handle_async_request(pinned)
            except (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx2.ConnectError,
                httpx2.ConnectTimeout,
            ):
                if index == len(addresses) - 1:
                    raise
                continue
            # Some SDKs follow redirects independently of the client setting.
            if response.has_redirect_location:
                await response.aclose()
                raise BlockedOutboundDestination("Outbound redirects are disabled")
            return response


class PinnedStreamTransport(_PinnedStreamMixin, httpx.AsyncHTTPTransport):
    pass


class PinnedStreamTransportV2(_PinnedStreamMixin, httpx2.AsyncHTTPTransport):
    pass


async def mcp_http_client(
    *, url: str, headers: dict[str, str] | None, timeout: float, read_timeout: float
) -> httpx2.AsyncClient:
    """The MCP v2 SDK takes an httpx2 client and needs unbuffered streams."""
    addresses = await resolve_destination(url, Destination.MCP, "MCP URL")
    timeouts = httpx2.Timeout(effective_http_timeout(timeout), read=read_timeout)
    if addresses is None:
        return httpx2.AsyncClient(
            headers=headers, timeout=timeouts, follow_redirects=True
        )
    # Host is always overwritten by the transport, even for existing credentials.
    headers = {
        key: value for key, value in (headers or {}).items() if key.lower() != "host"
    }
    validate_outbound_headers(headers)
    return httpx2.AsyncClient(
        headers=headers,
        timeout=timeouts,
        transport=PinnedStreamTransportV2(httpx2.URL(url), addresses),
        trust_env=False,
        follow_redirects=False,
    )
