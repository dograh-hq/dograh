"""Hosted destination contracts. All external DNS and HTTP sends are synthetic."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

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
from api.services.workflow.destinations import validate_workflow_destinations
from api.utils import outbound_sessions, url_security
from api.utils.template_renderer import render_url_template
from api.utils.url_security import Destination, resolve_destination

USER = SimpleNamespace(selected_organization_id=17, id=3, provider_id="user")
PUBLIC = "8.8.8.8"


@pytest.fixture(autouse=True)
def hosted(monkeypatch):
    monkeypatch.setattr(url_security, "DEPLOYMENT_MODE", "saas")
    lookup = Mock(return_value=[PUBLIC])
    answer = SimpleNamespace(addresses=lookup)
    monkeypatch.setattr("dns.resolver.resolve_name", Mock(return_value=answer))
    monkeypatch.setattr(
        "dns.asyncresolver.resolve_name", AsyncMock(return_value=answer)
    )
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


@pytest.mark.parametrize("url", ["", "   "])
async def test_http_tool_can_be_created_before_its_url_is_set(monkeypatch, hosted, url):
    # The Create Tool dialog has no URL field: it saves the tool with an empty
    # URL and the user sets it on the edit page.
    definition = {"type": "http_api", "config": {"method": "POST", "url": url}}
    db = tool_management.db_client
    monkeypatch.setattr(tool_management, "enforce_tool_authoring_limit", AsyncMock())
    monkeypatch.setattr(tool_management, "build_tool_response", Mock())
    monkeypatch.setattr(tool_management, "capture_tenant_event", AsyncMock())
    monkeypatch.setattr(db, "create_tool", AsyncMock())
    await tool_management.create_tool_for_user(
        CreateToolRequest(category="http_api", name="test", definition=definition),
        USER,
    )
    db.create_tool.assert_called_once()
    hosted.assert_not_called()


async def test_workflow_checks_all_three_fields_and_never_resolves_placeholders(hosted):
    errors = await validate_workflow_destinations(
        {
            "nodes": [
                {
                    "id": "start",
                    "data": {
                        "pre_call_fetch_mode": "always",
                        "pre_call_fetch_url": "https://{{host}}/path",
                    },
                },
                {
                    "id": "hook",
                    "data": {"endpoint_url": "https://localhost/path?secret=redact"},
                },
                {
                    "id": "qa",
                    "data": {
                        "qa_use_workflow_llm": False,
                        "qa_provider": "azure",
                        "qa_endpoint": "https://service.example/?key=redact",
                    },
                },
                {
                    "id": "ok",
                    "data": {
                        "pre_call_fetch_mode": "always",
                        "pre_call_fetch_url": "https://service.example/{{id}}?foo={{name}}",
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
    hosted.assert_called_once_with()
    url_security.dns.asyncresolver.resolve_name.assert_awaited_once_with(
        "service.example", lifetime=url_security._DNS_TIMEOUT, search=False
    )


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
        hosted.return_value = ["10.0.0.1"]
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
        await organization._run_preprocess_hook(
            "ari",
            {
                "ari_endpoint": "https://pbx.example",
                "external_pbx": {field: {"url": "http://localhost"}},
            },
        )
    assert caught.value.status_code == 422


async def test_ari_validates_dns_and_literals_before_socket(hosted):
    hosted.return_value = [PUBLIC, "10.0.0.1"]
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


def test_trace_exporter_pins_verified_host_and_rechecks_on_next_export(
    hosted, monkeypatch
):
    url = "https://traces.example/api/public/otel/v1/traces"
    hosted.return_value = [PUBLIC, "1.1.1.1"]
    attempts = []

    def attempt(adapter, request, **kwargs):
        pool = adapter.get_connection_with_tls_context(request, True)
        attempts.append(pool.host)
        assert (
            pool.assert_hostname == pool.conn_kw["server_hostname"] == "traces.example"
        )
        assert request.headers["Host"] == "traces.example"
        if len(attempts) == 1:
            raise requests.ConnectTimeout()
        return requests.Response()

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", attempt)
    with outbound_sessions.trace_exporter_options(url)["session"] as session:
        assert not session.trust_env and session.max_redirects == 0
        adapter = session.get_adapter(url)
        request = requests.Request("POST", url).prepare()
        adapter.send(request, timeout=5)
        assert attempts == [PUBLIC, "1.1.1.1"]
        hosted.return_value = ["10.0.0.1"]
        with pytest.raises(ValueError):
            adapter.send(request, timeout=5)
        assert attempts == [PUBLIC, "1.1.1.1"]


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


async def test_parked_telephony_config_can_be_checked_and_reactivated(monkeypatch):
    row = SimpleNamespace(
        provider="ari", credentials={"ari_endpoint": "https://pbx.example"}
    )
    lookup = AsyncMock(return_value=row)
    db = organization.db_client
    monkeypatch.setattr(db, "get_telephony_configuration_for_org", lookup)
    monkeypatch.setattr(
        db, "set_telephony_configuration_active", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(organization, "_detail_response", AsyncMock(return_value=row))
    assert await organization.reactivate_telephony_configuration(42, USER) is row
    lookup.assert_any_await(42, USER.selected_organization_id, active_only=False)
    db.set_telephony_configuration_active.assert_awaited_once()


def test_minimax_us_west_and_query_free_registered_defaults():
    model_destinations.validate_provider_origin(
        "https://api-uw.minimax.io/v1/t2a_v2", "minimax"
    )
    with pytest.raises(BlockedOutboundDestination):
        model_destinations.validate_provider_origin(
            "https://api-uw.minimax.io.example/v1", "minimax"
        )
    for providers in REGISTRY.values():
        for schema in providers.values():
            for name in ("base_url", "endpoint"):
                field = schema.model_fields.get(name)
                if field and isinstance(field.default, str):
                    assert "?" not in field.default


@pytest.mark.parametrize("timeout, budget", [(None, None), (12, 6)])
async def test_ari_handshake_uses_next_approved_address_but_never_replays_body(
    hosted, monkeypatch, timeout, budget
):
    hosted.return_value = [PUBLIC, "1.1.1.1"]
    first = AsyncMock()
    first.__aenter__.side_effect = OSError("connect failed")
    second = AsyncMock()
    connect = Mock(side_effect=[first, second])
    monkeypatch.setattr(outbound_sessions, "_DirectConnection", connect)
    with pytest.raises(OSError, match="after handshake"):
        async with outbound_sessions.user_websocket(
            "wss://pbx.example", open_timeout=timeout
        ):
            raise OSError("after handshake")
    assert [call.kwargs["host"] for call in connect.call_args_list] == [
        PUBLIC,
        "1.1.1.1",
    ]
    assert [call.kwargs["open_timeout"] for call in connect.call_args_list] == [
        budget,
        budget,
    ]
    second.__aexit__.assert_awaited_once()


async def test_dns_timeout_cancels_pending_io_and_allows_new_work(monkeypatch):
    import asyncio

    stopped = asyncio.Event()

    async def wait_for_lookup(*args, **kwargs):
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    with monkeypatch.context() as patch:
        patch.setattr(url_security, "_DNS_TIMEOUT", 0.01)
        patch.setattr("dns.asyncresolver.resolve_name", wait_for_lookup)
        with pytest.raises(
            tool_management.ToolManagementError, match="Could not resolve"
        ):
            await tool_management.validate_tool_destination(
                {"type": "http_api", "config": {"url": "https://slow.example"}}
            )
    assert stopped.is_set()
    assert await resolve_destination("https://fast.example", Destination.HTTP) == [
        PUBLIC
    ]


async def test_url_fallback_is_encoded_before_fragment_validation():
    template = "https://shop.example/{{sku | fallback:SKU#1}}"
    await resolve_destination(template, Destination.HTTP_TEMPLATE)
    assert render_url_template(template, {}) == "https://shop.example/SKU%231"
    with pytest.raises(BlockedOutboundDestination):
        await resolve_destination(template + "#fragment", Destination.HTTP_TEMPLATE)


async def test_inactive_workflow_fields_skip_policy_and_dns(hosted):
    url = "https://internal.example"
    nodes = [
        {"id": str(i), "data": data}
        for i, data in enumerate(
            [
                {"pre_call_fetch_mode": "disabled", "pre_call_fetch_url": url},
                {"pre_call_fetch_url": url},
                {
                    "qa_enabled": False,
                    "qa_use_workflow_llm": False,
                    "qa_provider": "azure",
                    "qa_endpoint": url,
                },
                {"qa_use_workflow_llm": True, "qa_endpoint": url},
                {
                    "qa_use_workflow_llm": False,
                    "qa_provider": "openai",
                    "qa_endpoint": url,
                },
                {
                    "enabled": False,
                    "endpoint_url": url,
                    "custom_headers": [{"key": "Host"}],
                },
            ]
        )
    ]
    assert not await validate_workflow_destinations({"nodes": nodes})
    hosted.assert_not_called()


async def test_reserved_webhook_headers_are_field_errors_and_have_their_own_failure_code():
    from api.errors.failure import ErrorSource, classify_exception

    errors = await validate_workflow_destinations(
        {
            "nodes": [
                {
                    "id": "hook",
                    "data": {
                        "endpoint_url": "https://example.org",
                        "custom_headers": [{"key": "Host", "value": "custom"}],
                    },
                }
            ]
        }
    )
    assert [error["field"] for error in errors] == ["data.custom_headers"]
    with pytest.raises(BlockedOutboundDestination) as exc:
        url_security.validate_outbound_headers({"Transfer-Encoding": "custom"})
    failure = classify_exception(exc.value, source=ErrorSource.TOOL)
    assert failure.code == "outbound-header-blocked"
    assert "headers" in failure.external_message


async def test_builder_restore_checks_stored_snapshot(monkeypatch):
    from api.services.workflow.builder_runtime import conversations

    graph = {"nodes": [{"id": "hook", "data": {"endpoint_url": "http://localhost"}}]}
    row = {"id": "conversation", "workflow_id": 42, "start_definition": graph}
    monkeypatch.setattr(conversations, "get", AsyncMock(return_value=row))
    monkeypatch.setattr(conversations, "_has_active_run", AsyncMock(return_value=False))
    db = conversations.db_client
    monkeypatch.setattr(
        db,
        "get_workflow",
        AsyncMock(return_value=SimpleNamespace(workflow_definition={})),
    )
    monkeypatch.setattr(db, "save_workflow_draft", AsyncMock())
    with pytest.raises(HTTPException, match="endpoint_url"):
        await conversations.restore_start(USER, "conversation")
    db.save_workflow_draft.assert_not_awaited()


async def test_duplicate_reports_every_blocked_node(monkeypatch):
    from api.routes import workflow

    nodes = [
        {"id": key, "data": {"endpoint_url": "http://localhost"}}
        for key in ("first", "second")
    ]
    db = workflow.db_client
    monkeypatch.setattr(db, "get_workflow", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(
        db,
        "get_draft_version",
        AsyncMock(return_value=SimpleNamespace(workflow_json={"nodes": nodes})),
    )
    monkeypatch.setattr(db, "create_workflow", AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await workflow.duplicate_workflow_endpoint(42, USER)
    assert exc.value.status_code == 422
    assert [error["id"] for error in exc.value.detail["errors"]] == ["first", "second"]
    db.create_workflow.assert_not_awaited()


@pytest.mark.parametrize("azure", [False, True])
async def test_embedding_service_releases_client_on_error(azure):
    from contextlib import aclosing

    from api.services.gen_ai.embedding.factory import build_embedding_service

    service = await build_embedding_service(
        db_client=Mock(),
        provider="azure" if azure else "openai",
        api_key="key",
        model="deployment",
        base_url="https://service.example",
        endpoint="https://service.example",
    )
    with pytest.raises(RuntimeError):
        async with aclosing(service):
            raise RuntimeError("aborted")
    assert service.client.is_closed()


@pytest.mark.parametrize(
    "provider, origin",
    [
        ("minimax", "https://api-uw.minimax.io/v1/t2a_v2"),
        ("huggingface", "https://router.huggingface.co/hf-inference"),
    ],
)
def test_shared_connection_enforces_speech_origin_before_first_role_is_selected(
    provider, origin
):
    from api.services.configuration.model_connections import (
        validate_provider_connection,
    )

    credentials = {"api_key": "test"}
    custom = "https://custom.example/v1"
    with pytest.raises(HTTPException, match="Invalid model service destination"):
        validate_provider_connection(provider, credentials, {"base_url": custom})
    service = validate_provider_connection(provider, credentials, {"base_url": origin})
    assert service.base_url == origin
    # Existing LLM-only selections use the pinned SDK. They never open a speech socket.
    model_destinations.validate_provider_origin(custom, provider, role="llm")


@pytest.mark.parametrize("provider", ["minimax", "huggingface"])
async def test_legacy_connection_rename_preserves_llm_use_but_restore_checks_speech(
    monkeypatch, hosted, provider
):
    db = model_connections.db_client
    row = SimpleNamespace(
        uuid=str(uuid4()),
        name="old",
        provider=provider,
        credentials={"api_key": "key"},
        connection_settings={"base_url": "https://custom.example/v1"},
        revision=1,
        is_active=True,
    )
    monkeypatch.setattr(db, "get_provider_connection", AsyncMock(return_value=row))
    monkeypatch.setattr(db, "update_provider_connection", AsyncMock(return_value=row))
    monkeypatch.setattr(db, "restore_provider_connection", AsyncMock())
    monkeypatch.setattr(
        model_connections, "validate_provider_connection_credentials", AsyncMock()
    )
    rename = ProviderConnectionUpdate(
        name="renamed", connection_settings=row.connection_settings
    )
    await model_connections.update_connection(row.uuid, rename, USER)
    db.update_provider_connection.assert_awaited_once()
    hosted.assert_not_called()
    model_connections.validate_provider_connection_credentials.assert_not_awaited()

    row.is_active = False
    db.get_provider_connection.side_effect = [None, row, row]
    with pytest.raises(HTTPException) as exc:
        await model_connections.update_connection(row.uuid, rename, USER)
    assert exc.value.status_code == 404
    db.update_provider_connection.assert_awaited_once()
    with pytest.raises(HTTPException, match="Invalid model service destination") as exc:
        await model_connections.restore_connection(row.uuid, USER)
    assert exc.value.status_code == 422
    db.restore_provider_connection.assert_not_awaited()


@pytest.mark.parametrize(
    "endpoint, error",
    [
        ("https://localhost", "must use public"),
        ("https://missing.example", "Could not resolve the telephony hostname"),
    ],
)
async def test_telephony_destination_errors_on_save_and_reactivation(
    monkeypatch, endpoint, error
):
    url_security.dns.asyncresolver.resolve_name.side_effect = TimeoutError
    db = organization.db_client
    row = SimpleNamespace(provider="ari", credentials={"ari_endpoint": endpoint})
    monkeypatch.setattr(
        db, "get_telephony_configuration_for_org", AsyncMock(return_value=row)
    )
    monkeypatch.setattr(db, "set_telephony_configuration_active", AsyncMock())
    with pytest.raises(HTTPException, match=error) as exc:
        await organization._run_preprocess_hook(row.provider, row.credentials)
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException, match=error) as exc:
        await organization.reactivate_telephony_configuration(42, USER)
    assert exc.value.status_code == 422
    db.set_telephony_configuration_active.assert_not_awaited()


async def test_langfuse_resolution_failure_does_not_save(monkeypatch):
    url_security.dns.asyncresolver.resolve_name.side_effect = (
        url_security.dns.resolver.NXDOMAIN
    )
    db = organization.db_client
    monkeypatch.setattr(db, "get_configuration", AsyncMock(return_value=None))
    monkeypatch.setattr(db, "upsert_configuration", AsyncMock())
    request = organization.LangfuseCredentialsRequest(
        host="https://missing.example",
        public_key="key",
        secret_key="secret",
        project_id="project",
    )
    with pytest.raises(
        HTTPException, match="Could not resolve the Langfuse hostname"
    ) as exc:
        await organization.save_langfuse_credentials(request, USER)
    assert exc.value.status_code == 422
    db.upsert_configuration.assert_not_awaited()
