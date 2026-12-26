from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.services.configuration.check_validity import UserConfigurationValidator
from api.services.configuration.registry import (
    ServiceProviders,
    SpeachesLLMConfiguration,
)
from api.services.gen_ai.embedding.openai_service import OpenAIEmbeddingService
from api.services.pipecat.service_factory import (
    create_llm_service_from_provider,
    create_stt_service,
    create_tts_service,
)
from api.utils.url_security import validate_user_configured_service_url


def test_oss_allows_local_service_urls(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "oss")

    validate_user_configured_service_url(
        "http://localhost:11434/v1",
        field_name="base_url",
    )


@pytest.mark.asyncio
async def test_oss_http_tool_accepts_compressed_responses_from_local_service(
    monkeypatch,
):
    import gzip

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from api.services.workflow.tools.custom_tool import execute_http_tool

    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "oss")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    payload = "x" * (2 * 1024 * 1024 + 1)

    async def export(request):
        return web.Response(
            body=gzip.compress(payload.encode()),
            headers={"Content-Encoding": "gzip"},
        )

    app = web.Application()
    app.router.add_get("/export", export)
    async with TestServer(app, host="127.0.0.1") as server:
        tool = SimpleNamespace(
            name="Internal export",
            tool_uuid="internal-export",
            definition={
                "config": {"method": "GET", "url": str(server.make_url("/export"))}
            },
        )
        result = await execute_http_tool(tool, {})

    assert result["status"] == "success"
    assert result["data"]["raw_response"] == payload


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:11434/v1",
        "http://127.0.0.1:11434/v1",
        "http://10.0.0.10/v1",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.1/v1",
    ],
)
def test_saas_blocks_local_and_internal_service_urls(url, monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    with pytest.raises(ValueError):
        validate_user_configured_service_url(
            url,
            field_name="base_url",
        )


def test_saas_rejects_unsupported_service_url_schemes(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    with pytest.raises(ValueError, match="http, https, ws, or wss"):
        validate_user_configured_service_url(
            "file:///etc/passwd",
            field_name="base_url",
        )


def test_saas_checks_resolved_hostname_ips(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    def fake_resolve(*_args, **_kwargs):
        return SimpleNamespace(addresses=lambda: ["10.0.0.10"])

    monkeypatch.setattr("dns.resolver.resolve_name", fake_resolve)

    with pytest.raises(ValueError, match="public IP"):
        validate_user_configured_service_url(
            "https://internal.example.com/v1",
            field_name="base_url",
        )


def test_saas_allows_public_service_url(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    def fake_resolve(*_args, **_kwargs):
        return SimpleNamespace(addresses=lambda: ["8.8.8.8"])

    monkeypatch.setattr("dns.resolver.resolve_name", fake_resolve)

    validate_user_configured_service_url(
        "https://api.example.com/v1",
        field_name="base_url",
    )


def test_saas_allows_public_websocket_service_url(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    def fake_resolve(*_args, **_kwargs):
        return SimpleNamespace(addresses=lambda: ["8.8.8.8"])

    monkeypatch.setattr("dns.resolver.resolve_name", fake_resolve)

    validate_user_configured_service_url(
        "wss://api.example.com/v1",
        field_name="base_url",
    )


def test_saas_blocks_local_websocket_service_url(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    with pytest.raises(ValueError, match="localhost"):
        validate_user_configured_service_url(
            "ws://localhost:8000/v1",
            field_name="base_url",
        )


def test_validator_blocks_speaches_local_base_url_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    validator = UserConfigurationValidator()
    config = SpeachesLLMConfiguration()

    result = validator._validate_service(config, "llm")

    assert result == [
        {
            "model": "llm",
            "message": "base_url cannot point to localhost in SaaS mode",
        }
    ]


def test_validator_blocks_azure_private_endpoint_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    validator = UserConfigurationValidator()
    config = SimpleNamespace(
        provider=ServiceProviders.AZURE.value,
        endpoint="http://10.0.0.10/openai",
        api_key="test-key",
    )

    result = validator._validate_service(config, "llm")

    assert result == [
        {
            "model": "llm",
            "message": "endpoint must resolve to a public IP address in SaaS mode",
        }
    ]


def test_validator_allows_speaches_local_base_url_in_oss(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "oss")
    validator = UserConfigurationValidator()
    config = SpeachesLLMConfiguration()

    assert validator._validate_service(config, "llm") == []


def test_runtime_blocks_speaches_default_llm_base_url_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    with pytest.raises(HTTPException) as exc_info:
        create_llm_service_from_provider(
            provider=ServiceProviders.SPEACHES.value,
            model="llama3",
            api_key=None,
        )

    assert exc_info.value.status_code == 400
    assert "localhost" in exc_info.value.detail


def test_runtime_blocks_openai_private_base_url_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    with pytest.raises(HTTPException) as exc_info:
        create_llm_service_from_provider(
            provider=ServiceProviders.OPENAI.value,
            model="gpt-4.1",
            api_key="test-key",
            base_url="http://10.0.0.10/v1",
        )

    assert exc_info.value.status_code == 400
    assert "public IP" in exc_info.value.detail


def test_runtime_blocks_azure_private_endpoint_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    with pytest.raises(HTTPException) as exc_info:
        create_llm_service_from_provider(
            provider=ServiceProviders.AZURE.value,
            model="gpt-4.1-mini",
            api_key="test-key",
            endpoint="http://10.0.0.10/openai",
        )

    assert exc_info.value.status_code == 400
    assert "public IP" in exc_info.value.detail


@pytest.mark.parametrize(
    "model", ["eleven_flash_v2_5", "eleven_v3_conversational", "eleven_v4_turbo"]
)
def test_runtime_blocks_elevenlabs_local_tts_base_url_in_saas(monkeypatch, model):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    user_config = SimpleNamespace(
        tts=SimpleNamespace(
            provider=ServiceProviders.ELEVENLABS.value,
            api_key="test-key",
            model=model,
            voice="voice-id",
            speed=1.0,
            base_url="http://localhost:8000",
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        create_tts_service(user_config, audio_config=None)

    assert exc_info.value.status_code == 400
    assert "localhost" in exc_info.value.detail


def test_runtime_blocks_openai_stt_private_base_url_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    user_config = SimpleNamespace(
        stt=SimpleNamespace(
            provider=ServiceProviders.OPENAI.value,
            api_key="test-key",
            model="gpt-4o-transcribe",
            base_url="http://10.0.0.10/v1",
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        create_stt_service(user_config, audio_config=None)

    assert exc_info.value.status_code == 400
    assert "public IP" in exc_info.value.detail


def test_runtime_blocks_openai_stt_localhost_base_url_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    user_config = SimpleNamespace(
        stt=SimpleNamespace(
            provider=ServiceProviders.OPENAI.value,
            api_key="test-key",
            model="gpt-4o-transcribe",
            base_url="http://localhost:8000/v1",
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        create_stt_service(user_config, audio_config=None)

    assert exc_info.value.status_code == 400
    assert "localhost" in exc_info.value.detail


def test_runtime_blocks_openai_tts_private_base_url_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    user_config = SimpleNamespace(
        tts=SimpleNamespace(
            provider=ServiceProviders.OPENAI.value,
            api_key="test-key",
            model="gpt-4o-mini-tts",
            voice="alloy",
            base_url="http://10.0.0.10/v1",
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        create_tts_service(user_config, audio_config=None)

    assert exc_info.value.status_code == 400
    assert "public IP" in exc_info.value.detail


def test_runtime_blocks_openai_tts_localhost_base_url_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    user_config = SimpleNamespace(
        tts=SimpleNamespace(
            provider=ServiceProviders.OPENAI.value,
            api_key="test-key",
            model="gpt-4o-mini-tts",
            voice="alloy",
            base_url="http://localhost:8000/v1",
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        create_tts_service(user_config, audio_config=None)

    assert exc_info.value.status_code == 400
    assert "localhost" in exc_info.value.detail


def test_embedding_service_blocks_private_base_url_in_saas(monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")

    with pytest.raises(ValueError, match="public IP"):
        OpenAIEmbeddingService(
            db_client=SimpleNamespace(),
            api_key="test-key",
            base_url="http://10.0.0.10/v1",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700:4700::1111"])
async def test_http_connection_uses_only_validated_address(monkeypatch, address):
    import httpx

    from api.utils.url_security import user_http_client

    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    lookups = []

    async def resolve(host, **kwargs):
        lookups.append(host)
        return SimpleNamespace(addresses=lambda: [address])

    async def send(transport, request):
        assert request.url.host == address
        assert request.url.port == 8443
        assert request.headers["host"] == "example.org:8443"
        assert request.extensions["sni_hostname"] == "example.org"
        assert request.url.raw_path == b"/path?q=1"
        return httpx.Response(
            302,
            headers={"Location": "http://localhost"},
            stream=httpx.ByteStream(b"redirect"),
        )

    monkeypatch.setattr("dns.asyncresolver.resolve_name", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with user_http_client(timeout=1) as client:
        response = await client.get(
            "https://example.org:8443/path?q=1", headers={"Host": "unrelated.example"}
        )
    assert lookups == ["example.org"]
    assert response.status_code == 302
    assert response.text == "redirect"


@pytest.mark.parametrize(
    "address",
    ["0.9.8.7", "::ffff:8.8.8.8", "64:ff9b::808:808", "fd00:ec2::254", "127.0.0.1"],
)
@pytest.mark.asyncio
async def test_rejects_entire_mixed_dns_answer(monkeypatch, address):
    import httpx

    from api.utils.url_security import user_http_client

    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        "dns.asyncresolver.resolve_name",
        AsyncMock(return_value=SimpleNamespace(addresses=lambda: ["8.8.8.8", address])),
    )

    async def unexpected(*args):
        pytest.fail(
            "A DNS answer containing a blocked address must be rejected before connecting"
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected)
    async with user_http_client(timeout=1) as client:
        with pytest.raises(ValueError, match="public IP"):
            await client.get("https://example.org")


@pytest.mark.asyncio
async def test_large_response_is_closed_before_return(monkeypatch):
    import httpx

    from api.utils import url_security

    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(url_security, "_MAX_RESPONSE_BYTES", 3)
    upstream = httpx.Response(200, stream=httpx.ByteStream(b"four"))

    async def send(*args):
        return upstream

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with url_security.user_http_client(timeout=1) as client:
        with pytest.raises(ValueError, match="exceeds"):
            await client.get("https://8.8.8.8")
    assert upstream.is_closed


@pytest.mark.asyncio
async def test_connect_timeout_leaves_time_for_next_address(monkeypatch):
    import asyncio
    import ipaddress

    import httpx

    from api.utils import url_security

    addresses = [ipaddress.ip_address(ip) for ip in ("1.1.1.1", "8.8.8.8")]
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        url_security,
        "public_addresses",
        AsyncMock(return_value=list(map(str, addresses))),
    )
    attempts = []

    async def send(transport, request):
        attempts.append(request.url.host)
        if len(attempts) == 1:
            connect_timeout = request.extensions["timeout"]["connect"]
            assert 0 < connect_timeout <= 0.25
            await asyncio.sleep(connect_timeout)
            raise httpx.ConnectTimeout("TCP connection timed out")
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with url_security.user_http_client(timeout=1) as client:
        assert (await client.get("https://example.test")).text == "ok"
    assert attempts == [str(ip) for ip in addresses]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_mcp", [False, True], ids=["http", "mcp"])
async def test_pinned_https_verifies_certificate_against_requested_hostname(
    monkeypatch, tmp_path, use_mcp
):
    import asyncio
    import ssl
    from datetime import UTC, datetime, timedelta

    import httpx
    import httpx2
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    from api.utils import url_security

    host = "voice.example.test"
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    # Pass the test CA directly to the transport. The truststore and certifi
    # defaults vary by OS and may already be cached by other tests.
    transport = httpx2.AsyncHTTPTransport if use_mcp else httpx.AsyncHTTPTransport
    original_init = transport.__init__

    def with_fixture_ca(self, *args, **kwargs):
        kwargs["verify"] = ssl.create_default_context(cafile=cert_file)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(transport, "__init__", with_fixture_ca)
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        url_security,
        "public_addresses",
        AsyncMock(return_value=["127.0.0.1"]),
    )

    async def serve(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context) as server:
        port = server.sockets[0].getsockname()[1]

        async def fetch(hostname):
            url = f"https://{hostname}:{port}/"
            if use_mcp:
                client = await url_security.mcp_http_client(
                    url=url, headers=None, timeout=3, read_timeout=5
                )
            else:
                client = url_security.user_http_client(timeout=3)
            async with client:
                return await client.get(url)

        assert (await fetch(host)).text == "ok"
        error = httpx2.ConnectError if use_mcp else httpx.ConnectError
        with pytest.raises(error, match="(?i)hostname mismatch"):
            await fetch("other.example.test")


@pytest.mark.asyncio
async def test_transfer_resolver_reports_rejected_response_as_request_failure(
    monkeypatch,
):
    import httpx

    from api.services.workflow.tools import transfer_resolver
    from api.utils import url_security

    async def respond(transport, request):
        return httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"")
        )

    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    with pytest.raises(transfer_resolver.TransferResolutionError) as exc:
        await transfer_resolver._execute_http_resolver(
            resolver={"url": "https://8.8.8.8/"},
            resolved_arguments={},
            organization_id=None,
            resolution_id="test",
        )
    assert exc.value.reason == "resolver_request_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "seconds"), [("saas", 60.0), ("oss", 90.0)])
async def test_http_tool_timeout_message_uses_deployment_deadline(
    monkeypatch, mode, seconds
):
    import httpx

    from api.services.workflow.tools.custom_tool import execute_http_tool
    from api.utils import url_security

    async def timeout(client, *args, **kwargs):
        assert client.timeout.connect == seconds
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", mode)
    monkeypatch.setattr(httpx.AsyncClient, "request", timeout)
    tool = SimpleNamespace(
        name="example",
        tool_uuid="test",
        definition={
            "config": {
                "url": "https://example.test",
                "method": "GET",
                "timeout_ms": 90000,
            }
        },
    )
    result = await execute_http_tool(tool, {})
    assert result["error"] == f"Request timed out after {seconds} seconds"
