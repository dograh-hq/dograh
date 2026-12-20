"""Hosted destination contracts. All external DNS and HTTP sends are synthetic."""

import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import requests
from fastapi import HTTPException

from api.errors import BlockedOutboundDestination
from api.routes import model_connections, organization, tool
from api.schemas.model_connections import ProviderConnectionUpdate
from api.schemas.tool import CreateToolRequest, UpdateToolRequest
from api.services import tool_management
from api.services.configuration import model_destinations
from api.services.configuration.check_validity import UserConfigurationValidator
from api.services.configuration.registry import REGISTRY
from api.services.pipecat.service_factory import create_llm_service_from_provider
from api.services.telephony.providers.ari import SPEC
from api.services.workflow.destinations import validate_workflow_destinations
from api.utils import outbound_sessions, url_security
from api.utils.template_renderer import render_url_template
from api.utils.url_security import Destination, resolve_destination

USER = SimpleNamespace(selected_organization_id=17, id=3, provider_id="user")
PUBLIC = "8.8.8.8"


@pytest.fixture(autouse=True)
def hosted(monkeypatch):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    lookup = Mock(return_value=[(None, None, None, None, (PUBLIC, 443))])
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return lookup


@pytest.mark.parametrize(
    "purpose", [Destination.HTTP, Destination.MCP, Destination.MODEL]
)
@pytest.mark.parametrize(
    "url",
    [
        "https://name:password@service.example",
        "https://service.example:0",
        "https://service.example:70000",
        "https://service.example/path#fragment",
        "https://service.example\\other",
        "https://{{host}}.example",
        "file:///path",
    ],
)
async def test_bad_authorities_never_reach_dns(hosted, purpose, url):
    with pytest.raises(ValueError):
        await resolve_destination(url, purpose)
    hosted.assert_not_called()


@pytest.mark.parametrize("mode", ["saas", "hosted", "unexpected", ""])
async def test_only_explicit_oss_bypasses_policy(monkeypatch, mode):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", mode)
    with pytest.raises(BlockedOutboundDestination):
        await resolve_destination("https://localhost", Destination.HTTP)
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "oss")
    assert await resolve_destination("https://localhost", Destination.HTTP) is None
    assert (
        render_url_template("https://{{host}}/path", {"host": "localhost"})
        == "https://localhost/path"
    )


@pytest.mark.parametrize(
    "category,config",
    [
        ("http_api", {"url": "https://localhost/test", "method": "GET"}),
        (
            "transfer_call",
            {
                "destination_source": "dynamic",
                "resolver": {"url": "https://localhost/test"},
            },
        ),
    ],
)
@pytest.mark.parametrize("operation", ["create", "update", "restore", "unarchive"])
async def test_tool_write_boundaries(monkeypatch, category, config, operation):
    definition = {"type": category, "config": config}
    existing = SimpleNamespace(
        category=category, definition=definition, status="archived"
    )
    db = tool_management.db_client
    monkeypatch.setattr(tool_management, "enforce_tool_authoring_limit", AsyncMock())
    monkeypatch.setattr(db, "get_tool_by_uuid", AsyncMock(return_value=existing))
    for name in ("create_tool", "update_tool", "unarchive_tool"):
        monkeypatch.setattr(db, name, AsyncMock())
    with pytest.raises((tool_management.ToolManagementError, HTTPException)) as caught:
        if operation == "create":
            await tool_management.create_tool_for_user(
                CreateToolRequest(
                    category=category, name="test", definition=definition
                ),
                USER,
            )
        elif operation == "unarchive":
            await tool.unarchive_tool("tool", USER)
        else:
            request = (
                UpdateToolRequest(status="active")
                if operation == "restore"
                else UpdateToolRequest(definition=definition)
            )
            await tool_management.update_tool_for_user("tool", request, USER)
    assert caught.value.status_code == 400
    db.create_tool.assert_not_called()
    db.update_tool.assert_not_called()
    db.unarchive_tool.assert_not_called()


async def test_workflow_checks_all_three_fields_and_never_resolves_placeholders(hosted):
    errors = await validate_workflow_destinations(
        {
            "nodes": [
                {
                    "id": "start",
                    "data": {"pre_call_fetch_url": "https://{{host}}/path"},
                },
                {
                    "id": "hook",
                    "data": {"endpoint_url": "https://localhost/path?secret=redact"},
                },
                {
                    "id": "qa",
                    "data": {"qa_endpoint": "https://service.example/?key=redact"},
                },
                {
                    "id": "ok",
                    "data": {
                        "pre_call_fetch_url": "https://service.example/{{id}}?foo={{name}}"
                    },
                },
            ]
        }
    )
    assert [error["field"] for error in errors] == [
        "data.pre_call_fetch_url",
        "data.endpoint_url",
        "data.qa_endpoint",
    ]
    assert "redact" not in str(errors)
    hosted.assert_called_once_with("service.example", None, type=socket.SOCK_STREAM)


async def test_connection_restore_and_changed_destination_do_not_probe_or_write(
    monkeypatch,
):
    db = model_connections.db_client
    existing = SimpleNamespace(
        provider="openai",
        credentials={"api_key": "secret"},
        connection_settings={"base_url": "https://localhost"},
        revision=1,
    )
    monkeypatch.setattr(db, "get_provider_connection", AsyncMock(return_value=existing))
    monkeypatch.setattr(db, "restore_provider_connection", AsyncMock())
    monkeypatch.setattr(
        model_connections, "validate_provider_connection_credentials", AsyncMock()
    )
    with pytest.raises(HTTPException) as caught:
        await model_connections.restore_connection("connection", USER)
    assert caught.value.status_code == 422
    db.restore_provider_connection.assert_not_called()
    with pytest.raises(HTTPException) as caught:
        await model_connections.update_connection(
            "connection",
            ProviderConnectionUpdate(
                connection_settings={"base_url": "https://new.example"}
            ),
            USER,
        )
    assert caught.value.status_code == 422
    model_connections.validate_provider_connection_credentials.assert_not_called()


def test_sync_key_probe_pins_address_and_keeps_host(monkeypatch):
    http = model_destinations._http
    send = Mock(return_value=http.Response(200, json={"data": [], "object": "list"}))
    monkeypatch.setattr(http.HTTPTransport, "handle_request", send)
    assert UserConfigurationValidator()._check_openai_api_key(
        "openai", "key", SimpleNamespace(base_url="https://service.example/v1")
    )
    request = send.call_args.args[0]
    assert request.url.host == PUBLIC
    assert (
        request.headers["Host"]
        == request.extensions["sni_hostname"]
        == "service.example"
    )


@pytest.mark.parametrize(
    "provider",
    [
        "openai",
        "azure",
        "openrouter",
        "speaches",
        "minimax",
        "sarvam",
        "huggingface",
        "atlascloud",
    ],
)
async def test_streaming_service_uses_pinned_sdk_transport(monkeypatch, provider):
    http = model_destinations._http
    send = AsyncMock(
        return_value=http.Response(200, json={"data": [], "object": "list"})
    )
    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", send)
    field = "endpoint" if provider == "azure" else "base_url"
    service = create_llm_service_from_provider(
        provider,
        "sarvam-105b" if provider == "sarvam" else "gpt-4o-mini",
        "key",
        **{field: "https://service.example/v1"},
    )
    async with service._client as sdk:
        await sdk.models.list()
    request = send.await_args.args[0]
    assert request.url.host == PUBLIC
    assert (
        request.headers["Host"]
        == request.extensions["sni_hostname"]
        == "service.example"
    )


async def test_model_rechecks_on_send_and_refuses_origin_change_or_redirect(
    monkeypatch, hosted
):
    http = model_destinations._http
    send = AsyncMock(
        return_value=http.Response(302, headers={"location": "https://other.example"})
    )
    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", send)
    url = "https://service.example"
    async with model_destinations.model_http_options(url)["http_client"] as client:
        with pytest.raises(BlockedOutboundDestination):
            await client.get("https://other.example")
        with pytest.raises(BlockedOutboundDestination):
            await client.get(url)
        hosted.return_value = [(None, None, None, None, ("10.0.0.1", 443))]
        with pytest.raises(BlockedOutboundDestination):
            await client.get(url)
    send.assert_awaited_once()


@pytest.mark.parametrize("field", ["location", "aws_region", "region", "credentials"])
def test_derived_service_origins_are_constrained(field):
    with pytest.raises(BlockedOutboundDestination):
        model_destinations.validate_derived_destinations(**{field: "invalid.example"})


@pytest.mark.parametrize("provider", model_destinations._PROVIDER_HOSTS)
def test_opaque_clients_reject_unapproved_hosts(provider):
    with pytest.raises(BlockedOutboundDestination):
        model_destinations.validate_provider_origin("https://other.example", provider)


def test_provider_endpoint_inventory():
    # Adding a new provider with configurable network routing needs an adapter.
    expected = {
        "LLM": {
            "openai",
            "atlascloud",
            "openrouter",
            "azure",
            "speaches",
            "huggingface",
            "minimax",
            "sarvam",
        },
        "REALTIME": {"azure_realtime"},
        "TTS": {"deepgram", "murf", "elevenlabs", "openai", "speaches", "minimax"},
        "STT": {"deepgram", "openai", "speaches", "huggingface", "elevenlabs"},
        "EMBEDDINGS": {"openrouter", "azure"},
    }
    for role, providers in REGISTRY.items():
        assert {
            provider
            for provider, schema in providers.items()
            if {"base_url", "endpoint"} & schema.model_fields.keys()
        } == expected[role.name]


@pytest.mark.parametrize("field", ["agent_api", "non_agent_api"])
async def test_ari_nested_endpoint_is_checked_before_preprocessing(field):
    with pytest.raises(HTTPException) as caught:
        await organization._validate_telephony_destinations(
            SPEC,
            {
                "ari_endpoint": "https://pbx.example",
                "external_pbx": {field: {"url": "http://localhost"}},
            },
        )
    assert caught.value.status_code == 422


async def test_ari_validates_dns_and_literals_before_socket(hosted):
    hosted.return_value = [
        (None, None, None, None, (ip, 443)) for ip in (PUBLIC, "10.0.0.1")
    ]
    async with outbound_sessions.user_aiohttp_session() as session:
        for url in ("https://pbx.example", "http://127.0.0.1"):
            with pytest.raises(BlockedOutboundDestination):
                await session.get(url)


async def test_ari_websocket_uses_validated_address(monkeypatch):
    connect = Mock(return_value=AsyncMock())
    monkeypatch.setattr(outbound_sessions, "_DirectConnection", connect)
    url = "wss://pbx.example:8443/ari/events"
    async with outbound_sessions.user_websocket(url):
        pass
    connect.assert_called_once_with(url, host=PUBLIC, port=8443, proxy=None)
    with pytest.raises(BlockedOutboundDestination):
        async with outbound_sessions.user_websocket("ws://localhost/ari/events"):
            pytest.fail("unexpected connection")
    connect.assert_called_once()


def test_trace_exporter_pins_verified_host_and_rechecks_on_next_export(hosted):
    url = "https://traces.example/api/public/otel/v1/traces"
    with outbound_sessions.trace_exporter_options(url)["session"] as session:
        assert not session.trust_env and session.max_redirects == 0
        adapter = session.get_adapter(url)
        request = requests.Request("POST", url).prepare()
        pool = adapter.get_connection_with_tls_context(request, True)
        assert pool.host == PUBLIC
        assert (
            pool.assert_hostname == pool.conn_kw["server_hostname"] == "traces.example"
        )
        assert request.headers["Host"] == "traces.example"
        hosted.return_value = [(None, None, None, None, ("10.0.0.1", 443))]
        with pytest.raises(ValueError):
            adapter.get_connection_with_tls_context(request, True)


async def test_trace_credentials_are_not_reused_on_host_change(monkeypatch):
    db = organization.db_client
    current = SimpleNamespace(
        value={
            "host": "https://old.example",
            "public_key": "public",
            "secret_key": "private",
        }
    )
    monkeypatch.setattr(db, "get_configuration", AsyncMock(return_value=current))
    monkeypatch.setattr(db, "upsert_configuration", AsyncMock())
    request = organization.LangfuseCredentialsRequest(
        host="https://new.example",
        public_key="new",
        secret_key=organization.mask_key("private"),
        project_id="project",
    )
    with pytest.raises(HTTPException, match="Re-enter"):
        await organization.save_langfuse_credentials(request, USER)
    db.upsert_configuration.assert_not_called()


def test_masked_telephony_password_stays_bound_to_endpoint():
    old = {"ari_endpoint": "https://old.example", "app_password": "private"}
    new = {
        "ari_endpoint": "https://new.example",
        "app_password": organization.mask_key("private"),
    }
    with pytest.raises(HTTPException, match="Re-enter"):
        organization.preserve_masked_fields("ari", new, old)
    new["app_password"] = "private"
    organization.preserve_masked_fields("ari", new, old)


def test_masked_qa_key_stays_bound_to_endpoint():
    from api.services.configuration.masking import merge_workflow_api_keys

    def definition(host, key):
        return {
            "nodes": [
                {
                    "type": "qa",
                    "id": "qa",
                    "data": {"qa_endpoint": host, "qa_api_key": key},
                }
            ]
        }

    with pytest.raises(BlockedOutboundDestination):
        merge_workflow_api_keys(
            definition("https://new.example", organization.mask_key("private")),
            definition("https://old.example", "private"),
        )


@pytest.mark.parametrize("role", ["tts", "stt", "embeddings"])
async def test_speech_and_embedding_clients_use_guarded_sdk(monkeypatch, role):
    from api.services.gen_ai.embedding.openai_service import OpenAIEmbeddingService
    from api.services.pipecat.service_factory import (
        create_stt_service,
        create_tts_service,
    )

    http = model_destinations._http
    send = AsyncMock(
        return_value=http.Response(200, json={"data": [], "object": "list"})
    )
    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", send)
    base = "https://service.example/v1"
    if role == "embeddings":
        sdk = OpenAIEmbeddingService(
            db_client=Mock(), api_key="key", base_url=base
        ).client
    else:
        config = SimpleNamespace(
            provider="openai",
            model="tts-1" if role == "tts" else "whisper-1",
            api_key="key",
            base_url=base,
            voice="alloy",
            language="en",
        )
        factory = create_tts_service if role == "tts" else create_stt_service
        sdk = factory(
            SimpleNamespace(**{role: config}),
            SimpleNamespace(
                transport_in_sample_rate=16000, transport_out_sample_rate=24000
            ),
        )._client
    async with sdk:
        await sdk.models.list()
    request = send.await_args.args[0]
    assert request.url.host == PUBLIC
    assert (
        request.headers["Host"]
        == request.extensions["sni_hostname"]
        == "service.example"
    )


@pytest.mark.parametrize(
    "name", ["Host", "Content-Length", "transfer-encoding", "Proxy-Authorization"]
)
async def test_reserved_tool_headers_rejected_before_dns(hosted, name):
    definition = {
        "type": "http_api",
        "config": {"url": "https://service.example", "headers": {name: "custom"}},
    }
    with pytest.raises(tool_management.ToolManagementError, match="framing"):
        await tool_management.validate_tool_destination(definition)
    hosted.assert_not_called()
