"""
Common utilities.
Shared functions used across the application.
"""

import ipaddress
import re

from loguru import logger

from api.constants import BACKEND_API_ENDPOINT
from api.utils.tunnel import TunnelURLProvider


def get_scheme(url: str) -> str | None:
    """
    Extract scheme from a given URL if present.
    Returns None if not found
    """
    idx = url.find("://")
    if idx == -1:
        return None
    return url[:idx]


def is_local_or_private_url(url: str) -> bool:
    """True when the URL's host is localhost or a private/reserved/loopback IP.

    Such an address is not reachable from the public internet, so external callers
    (telephony webhooks/callbacks) can't reach it directly — the backend resolves a
    Cloudflare tunnel URL at runtime instead. A public IP or a hostname/domain
    returns False (assumed publicly reachable).
    """
    host = url
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0]
    # Drop any userinfo; only the host and port decide reachability.
    if "@" in host:
        host = host.rsplit("@", 1)[1]
    # Strip a :port suffix (skip bare IPv6, which contains multiple colons).
    if host.startswith("["):
        # Bracketed IPv6 literal: the address is what sits inside the brackets.
        bracket_end = host.find("]")
        if bracket_end != -1:
            host = host[1:bracket_end]
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]

    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # hostname / domain -> assume publicly reachable
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    # Carrier-grade NAT (RFC 6598) — behind NAT, not publicly reachable. Kept in
    # sync with scripts/lib/setup_common.sh:dograh_is_local_ipv4.
    return isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network(
        "100.64.0.0/10"
    )


def _validate_url(url: str) -> None:
    """
    Validate URL format and raise ValueError for invalid URLs.

    Checks for:
    - Empty or whitespace-only URLs
    - Malformed schemes (single slash, missing colon/slashes)
    - Invalid/unsupported schemes
    - Invalid ports (non-numeric, out of range, empty)
    - Missing hosts
    - Invalid characters in hostname (whitespace)
    """
    # Check for empty or whitespace-only URLs
    if not url or not url.strip():
        raise ValueError(
            f"Invalid BACKEND_API_ENDPOINT: URL cannot be empty or whitespace"
        )

    # Check for malformed schemes (single slash like http:/localhost)
    if re.match(r"^https?:/[^/]", url):
        raise ValueError(f"Invalid BACKEND_API_ENDPOINT: malformed scheme in '{url}'")

    # Check for malformed scheme separators (http// or http:xyz without //)
    if re.match(r"^https?//[^/]", url) or re.match(r"^https?:[^/]", url):
        raise ValueError(
            f"Invalid BACKEND_API_ENDPOINT: malformed scheme separator in '{url}'"
        )

    # Check for invalid/unsupported schemes
    scheme = get_scheme(url)
    if scheme and scheme not in ("http", "https"):
        raise ValueError(
            f"Invalid BACKEND_API_ENDPOINT: unsupported scheme '{scheme}' in '{url}'"
        )

    # Parse URL for further validation
    if scheme:
        # URL has a scheme, extract host part
        host_part = url[len(scheme) + 3 :]  # Skip "scheme://"
    else:
        host_part = url

    # Strip trailing slash for host validation
    host_part = host_part.rstrip("/")

    # Check for missing host
    if not host_part or not host_part.strip():
        raise ValueError(f"Invalid BACKEND_API_ENDPOINT: missing host in '{url}'")

    # Check for invalid characters in hostname (whitespace)
    if re.search(r"\s", host_part):
        raise ValueError(
            f"Invalid BACKEND_API_ENDPOINT: invalid characters in hostname '{url}'"
        )

    # A backend endpoint is an origin, optionally with a path prefix. Callers
    # append their callback paths to it, so a query or fragment would swallow
    # everything appended after it.
    if re.search(r"[?#]", host_part):
        raise ValueError(
            f"Invalid BACKEND_API_ENDPOINT: query or fragment not allowed in '{url}'"
        )

    # Split the authority (host[:port]) from any path; only the authority
    # carries the host and port.
    authority = re.split(r"[/?#]", host_part, maxsplit=1)[0]

    # Drop any userinfo; only the host and port are validated here.
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]

    # Separate host from port. A bracketed IPv6 literal keeps its own colons, so
    # the port only starts after the closing bracket.
    if authority.startswith("["):
        bracket_end = authority.find("]")
        if bracket_end == -1:
            raise ValueError(
                f"Invalid BACKEND_API_ENDPOINT: unterminated IPv6 literal in '{url}'"
            )
        host = authority[: bracket_end + 1]
        remainder = authority[bracket_end + 1 :]
        if remainder and not remainder.startswith(":"):
            raise ValueError(
                f"Invalid BACKEND_API_ENDPOINT: invalid characters after host in '{url}'"
            )
        port_str = remainder[1:] if remainder else None
        # A bracketed host has to be an IPv6 address, not just any text.
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            raise ValueError(
                f"Invalid BACKEND_API_ENDPOINT: invalid IPv6 address in '{url}'"
            ) from None
    else:
        # More than one colon without brackets means an unbracketed IPv6
        # literal, which is ambiguous and not a valid URL authority.
        if authority.count(":") > 1:
            raise ValueError(
                f"Invalid BACKEND_API_ENDPOINT: unbracketed IPv6 host in '{url}'"
            )
        host, _, port = authority.partition(":")
        port_str = port if ":" in authority else None

    if not host:
        raise ValueError(f"Invalid BACKEND_API_ENDPOINT: missing host in '{url}'")

    if port_str is not None:
        if not port_str:
            raise ValueError(f"Invalid BACKEND_API_ENDPOINT: empty port in '{url}'")
        # isdigit() also accepts non-ASCII digits such as '٨' or '²', which int()
        # then either normalises silently or rejects with a bare ValueError. A
        # port has to be plain ASCII digits.
        if not (port_str.isascii() and port_str.isdigit()):
            raise ValueError(f"Invalid BACKEND_API_ENDPOINT: invalid port in '{url}'")
        if int(port_str) > 65535:
            raise ValueError(
                f"Invalid BACKEND_API_ENDPOINT: port out of range in '{url}'"
            )


async def get_backend_endpoints() -> tuple[str, str]:
    """
    Get the backend endpoint URLs for external access (webhooks, callbacks, WebSocket connections).

    Priority:
        1. BACKEND_API_ENDPOINT environment variable (if set and not localhost)
        2. Cloudflared Tunnel URLs (fallback for localhost or missing env var)

    Protocol Handling:
        1. If URL has http:// - returns http:// and ws://
        2. If URL has https:// - returns https:// and wss://
        3. If URL has no protocol - defaults to http:// and ws://

    Returns:
        tuple[str, str]: (backend_endpoint, wss_backend_endpoint)

    Raises:
        ValueError: If no endpoint URL can be determined or URL is invalid
    """

    # If env var is explicitly set (even to empty/whitespace), validate it
    if BACKEND_API_ENDPOINT is not None:
        # Validate - this will raise for empty/whitespace
        _validate_url(BACKEND_API_ENDPOINT)

    if BACKEND_API_ENDPOINT:
        # Non-public address (localhost or a private/reserved IP) - the host isn't
        # reachable from the internet, so prefer a running Cloudflare tunnel's URL.
        if is_local_or_private_url(BACKEND_API_ENDPOINT):
            logger.debug(
                f"BACKEND_API_ENDPOINT is not publicly reachable ({BACKEND_API_ENDPOINT}), checking tunnel URL"
            )
            try:
                tunnel_urls = await TunnelURLProvider.get_tunnel_urls()
                if tunnel_urls:
                    logger.debug(
                        f"Tunnel URLs available, using tunnel URLs instead of localhost"
                    )
                    return tunnel_urls
                else:
                    logger.debug(
                        f"Tunnel URLs returned None, proceeding with localhost endpoint"
                    )
            except Exception as e:
                logger.debug(
                    f"No tunnel URLs available ({e}), proceeding with localhost endpoint"
                )

        try:
            # Parse the URL to validate and handle protocol
            scheme = get_scheme(BACKEND_API_ENDPOINT)

            if scheme:
                http_url = BACKEND_API_ENDPOINT.rstrip("/")
                ws_scheme = {"http": "ws", "https": "wss"}[scheme]
                ws_url = BACKEND_API_ENDPOINT.rstrip("/").replace(scheme, ws_scheme, 1)
            else:
                http_url = "http://" + BACKEND_API_ENDPOINT.rstrip("/")
                ws_url = "ws://" + BACKEND_API_ENDPOINT.rstrip("/")

            return http_url, ws_url

        except Exception as e:
            # Case 4: Invalid URL format
            raise ValueError(
                f"Invalid BACKEND_API_ENDPOINT format: '{BACKEND_API_ENDPOINT}' - {str(e)}"
            )

    # Second priority: Query cloudflared tunnel URL when no environment variable is set
    logger.debug("No BACKEND_API_ENDPOINT set, using tunnel URL")
    tunnel_urls = await TunnelURLProvider.get_tunnel_urls()
    if tunnel_urls:
        logger.debug(f"Retrieved tunnel URLs: {tunnel_urls}")
        return tunnel_urls
    else:
        logger.debug("No tunnel URLs available")
        raise ValueError(
            "No tunnel URL available. Please set BACKEND_API_ENDPOINT environment "
            "variable or ensure cloudflared service is running."
        )
