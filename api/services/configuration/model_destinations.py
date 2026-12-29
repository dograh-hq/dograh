"""Hosted model connection boundaries, including provider-derived origins."""

import json
import re

import httpx
import httpx2
import openai

from api.errors import BlockedOutboundDestination
from api.utils.url_security import (
    Destination,
    PinnedStreamTransport,
    PinnedStreamTransportV2,
    hosted,
    parse_destination,
    pinned_requests,
    resolve_destination_sync,
)

# These SDKs own their own sockets and cannot accept the pinned HTTP client.
# Only provider-operated endpoints can be used for those services in SaaS.
_PROVIDER_HOSTS = {
    "deepgram": r"api(?:[.](?:eu|au))?[.]deepgram[.]com",
    "elevenlabs": r"api(?:[.][a-z0-9-]+[.]residency)?[.]elevenlabs[.]io",
    "murf": r"(?:[a-z0-9-]+[.])?api[.]murf[.]ai",
    "huggingface": r"router[.]huggingface[.]co",
    "minimax": r"(?:api(?:-uw)?[.]minimax[.]io|api[.]minimaxi[.](?:chat|com))",
    "openai_realtime": r"api[.]openai[.]com",
    "azure_realtime": r"[a-z0-9-]+[.](?:openai[.]azure[.]com|services[.]ai[.]azure[.]com|cognitiveservices[.]azure[.]com)",
}


def validate_provider_origin(
    url: str, provider: str, *, role: str | None = None
) -> None:
    if not hosted() or provider not in _PROVIDER_HOSTS:
        return
    # A reusable connection has no fixed role. Its URL must work for speech
    # even when the LLM schema happens to validate first. Only an explicitly
    # selected LLM uses the pinned OpenAI-compatible transport.
    if role == "llm" and provider in {"minimax", "huggingface"}:
        return
    endpoint = parse_destination(url, Destination.MODEL)
    if (
        endpoint.scheme not in {"https", "wss"}
        or endpoint.port not in (None, 443)
        or not re.fullmatch(_PROVIDER_HOSTS[provider], endpoint.host)
    ):
        raise BlockedOutboundDestination(
            "This service requires a supported provider endpoint in SaaS mode"
        )


def validate_derived_destinations(
    *, location=None, region=None, aws_region=None, credentials=None
):
    if not hosted():
        return
    for label in (location, region, aws_region):
        if label and (
            not isinstance(label, str) or not re.fullmatch("[a-zA-Z0-9-]{1,63}", label)
        ):
            raise BlockedOutboundDestination("Invalid model service region")
    if credentials:
        # Google's service-account JSON can itself select a token endpoint.
        try:
            data = json.loads(credentials)
        except (ValueError, TypeError):
            raise BlockedOutboundDestination(
                "Invalid service account credentials"
            ) from None
        if (
            not isinstance(data, dict)
            or data.get("type") != "service_account"
            or data.get("universe_domain", "googleapis.com") != "googleapis.com"
            or data.get("token_uri")
            not in (
                "https://oauth2.googleapis.com/token",
                "https://accounts.google.com/o/oauth2/token",
            )
        ):
            raise BlockedOutboundDestination("Invalid service account destination")


def validate_service_destinations(service):
    validate_derived_destinations(
        **{
            key: getattr(service, key, None)
            for key in ("location", "region", "aws_region", "credentials")
        }
    )


# OpenAI switched HTTPX major versions. Use the transport matching the installed SDK.
_http = (
    httpx if issubclass(openai.DefaultAsyncHttpxClient, httpx.AsyncClient) else httpx2
)


class _ProbeTransport(_http.HTTPTransport):
    def __init__(self, url):
        super().__init__(trust_env=False)
        self.endpoint = _http.URL(url)

    def handle_request(self, request):
        addresses = resolve_destination_sync(
            str(self.endpoint), Destination.MODEL, "base_url"
        )
        if not addresses:
            raise BlockedOutboundDestination("No approved address")
        for index, pinned in enumerate(
            pinned_requests(request, self.endpoint, addresses)
        ):
            try:
                response = super().handle_request(pinned)
            except (_http.ConnectError, _http.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise
                continue
            if response.has_redirect_location:
                response.close()
                raise BlockedOutboundDestination("Model service redirects are disabled")
            return response


def model_http_options(url, *, probe=False):
    if not hosted() or not url:
        return {}
    if probe:
        client = _http.Client(
            transport=_ProbeTransport(url), trust_env=False, follow_redirects=False
        )
    else:
        transport = PinnedStreamTransport if _http is httpx else PinnedStreamTransportV2
        client = _http.AsyncClient(
            transport=transport(_http.URL(url)), trust_env=False, follow_redirects=False
        )
    return {"http_client": client}


def guard_openai_service(service, url):
    """Replace Pipecat's lazy SDK client before its first request.

    These services create their own client in __init__ and close it in cleanup.
    Keep the SDK's deployment paths, headers, and streaming semantics.
    """
    options = model_http_options(url)
    if options:
        service._client = service._client.with_options(**options)
    return service
