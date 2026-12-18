"""TunnelURLProvider reads the quick-tunnel URL from CLOUDFLARED_METRICS_URL.

The compose deployment keeps the default (the `cloudflared` service). An API
running on the host points it at a local cloudflared, or sets it empty when no
tunnel runs so /health stops probing a hostname that cannot resolve.
"""

from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from api.utils.tunnel import TunnelURLProvider

METRICS = 'cloudflared_tunnel_user_hostnames_counts{userHostname="https://abc-def.trycloudflare.com"} 1\n'


async def test_empty_metrics_url_skips_the_lookup():
    with (
        patch("api.utils.tunnel.CLOUDFLARED_METRICS_URL", ""),
        patch("api.utils.tunnel.aiohttp.ClientSession") as session,
    ):
        assert await TunnelURLProvider._get_cloudflared_urls() is None
    session.assert_not_called()


async def test_reads_the_configured_metrics_url():
    app = web.Application()

    async def metrics(_request):
        return web.Response(text=METRICS)

    app.router.add_get("/metrics", metrics)
    async with TestServer(app) as server:
        with patch(
            "api.utils.tunnel.CLOUDFLARED_METRICS_URL", str(server.make_url("/metrics"))
        ):
            urls = await TunnelURLProvider._get_cloudflared_urls()
    assert urls == (
        "https://abc-def.trycloudflare.com",
        "wss://abc-def.trycloudflare.com",
    )
