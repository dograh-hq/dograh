import json

import httpx
import pytest
from pydantic import ValidationError

from api.routes.node_types import list_node_types
from api.services.pipecat import pre_call_fetch as service
from api.services.pipecat.pre_call_fetch import _extract_initial_context
from api.services.workflow.dto import CustomHeaderDTO, StartCallNodeData
from api.services.workflow.template_variables import (
    PRE_CALL_FETCH_VARIABLES,
    RUN_CONTEXT_VARIABLES,
)
from api.utils.template_renderer import render_url_template


def _capture_requests(monkeypatch, response_json=None):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=response_json or {})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(service.httpx, "AsyncClient", lambda **kwargs: client)
    return requests


CAMPAIGN_ROW_CONTEXT = {
    "caller_number": "+390000000001",
    "called_number": "+390000000002",
    "id_zona": "Z 12",
    "id_campagna": 77,
    "flags": {"vip": True},
}


@pytest.mark.asyncio
async def test_default_body_matches_the_legacy_payload(monkeypatch):
    requests = _capture_requests(monkeypatch)
    await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        credential_uuid=None,
        call_context_vars=CAMPAIGN_ROW_CONTEXT,
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    request = requests[0]
    assert request.method == "POST"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {
        "event": "call_inbound",
        "call_inbound": {
            "agent_id": 7,
            "workflow_run_id": 51,
            "from_number": "+390000000001",
            "to_number": "+390000000002",
        },
    }


@pytest.mark.asyncio
async def test_custom_body_renders_row_variables_and_keeps_types(monkeypatch):
    requests = _capture_requests(monkeypatch)
    await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        method="POST",
        body_template={
            "zone": "{{id_zona}}",
            "campaign": "{{id_campagna}}",
            "label": "campaign-{{id_campagna}}",
            "flags": "{{flags}}",
            "run": "{{workflow_run_id}}",
            "missing": "{{not_in_row}}",
            "nested": ["{{initial_context.id_zona}}", 3, None],
        },
        credential_uuid=None,
        call_context_vars=CAMPAIGN_ROW_CONTEXT,
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    assert json.loads(requests[0].content) == {
        "zone": "Z 12",
        "campaign": 77,
        "label": "campaign-77",
        "flags": {"vip": True},
        "run": 51,
        "missing": "",
        "nested": ["Z 12", 3, None],
    }


@pytest.mark.asyncio
async def test_get_renders_url_query_and_sends_no_body(monkeypatch):
    requests = _capture_requests(monkeypatch)
    await service.execute_pre_call_fetch_result(
        url=(
            "https://hook.example/bot/slot?id_zona={{id_zona}}"
            "&id_campagna={{id_campagna}}&missing={{not_in_row}}"
        ),
        method="GET",
        body_template={"ignored": "{{id_zona}}"},
        credential_uuid=None,
        call_context_vars=CAMPAIGN_ROW_CONTEXT,
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    request = requests[0]
    assert request.method == "GET"
    assert str(request.url) == (
        "https://hook.example/bot/slot?id_zona=Z%2012&id_campagna=77&missing="
    )
    assert request.content == b""
    assert "Content-Type" not in request.headers
    assert request.headers["Idempotency-Key"] == "dograh-pre-call-51"


@pytest.mark.asyncio
async def test_custom_headers_render_but_cannot_replace_idempotency_key(
    monkeypatch,
):
    requests = _capture_requests(monkeypatch)
    await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        custom_headers=[
            CustomHeaderDTO(key="X-Zone", value="{{id_zona}}"),
            {"key": "X-Missing", "value": "pre-{{not_in_row}}"},
            {"key": "Idempotency-Key", "value": "client-chosen"},
            {"key": "", "value": "dropped"},
        ],
        credential_uuid=None,
        call_context_vars=CAMPAIGN_ROW_CONTEXT,
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    headers = requests[0].headers
    assert headers["X-Zone"] == "Z 12"
    assert headers["X-Missing"] == "pre-"
    assert headers["Idempotency-Key"] == "dograh-pre-call-51"


@pytest.mark.asyncio
async def test_context_cannot_override_agent_and_run_ids(monkeypatch):
    requests = _capture_requests(monkeypatch)
    await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        credential_uuid=None,
        call_context_vars={"agent_id": "spoofed", "workflow_run_id": "spoofed"},
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    body = json.loads(requests[0].content)["call_inbound"]
    assert body["agent_id"] == 7
    assert body["workflow_run_id"] == 51


@pytest.mark.asyncio
async def test_url_that_cannot_render_skips_the_request(monkeypatch):
    requests = _capture_requests(monkeypatch)
    result = await service.execute_pre_call_fetch_result(
        url="{{endpoint}}/lookup",
        credential_uuid=None,
        call_context_vars={},
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    assert requests == []
    assert result.outcome == "unavailable"


def test_url_template_allows_missing_values_only_in_the_query():
    url = "https://hook.example/slot?zone={{zone}}&campaign={{campaign}}#{{tab}}"

    with pytest.raises(ValueError):
        render_url_template(url, {"campaign": ""})
    assert (
        render_url_template(url, {"campaign": ""}, allow_missing_in_query=True)
        == "https://hook.example/slot?zone=&campaign=#"
    )
    # A missing path value never collapses the path to another endpoint.
    with pytest.raises(ValueError):
        render_url_template(
            "https://hook.example/accounts/{{id}}?x={{x}}",
            {},
            allow_missing_in_query=True,
        )


def test_url_template_ignores_query_characters_inside_placeholders():
    """A fallback containing "#" or "?" is placeholder text, not the query."""
    rendered = render_url_template(
        "https://api.example/items/{{sku | fallback:SKU#1}}?q={{q | fallback:a?b}}",
        {},
        allow_missing_in_query=True,
    )

    assert rendered == "https://api.example/items/SKU%231?q=a%3Fb"


def test_url_template_weekday_inherits_the_query_timezone():
    """{{current_weekday}} in the path follows a {{current_time_<TZ>}} in the
    query, as it does when the whole URL renders in one pass."""
    from datetime import datetime, timezone

    from api.utils.template_renderer import template_clock

    # 23:30 UTC on a Monday is already Tuesday in Tokyo.
    with template_clock(datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc)):
        rendered = render_url_template(
            "https://api.example/{{current_weekday}}?at={{current_time_Asia/Tokyo}}",
            {},
            allow_missing_in_query=True,
        )

    assert rendered.startswith("https://api.example/Tuesday?at=")


@pytest.mark.asyncio
async def test_missing_path_variable_skips_the_request(monkeypatch):
    requests = _capture_requests(monkeypatch)
    result = await service.execute_pre_call_fetch_result(
        url="https://hook.example/accounts/{{account_id}}",
        credential_uuid=None,
        call_context_vars={},
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    assert requests == []
    assert result.outcome == "unavailable"


@pytest.mark.asyncio
async def test_body_that_cannot_render_skips_the_request(monkeypatch):
    """A template error must not escape the fetch and block the call."""
    requests = _capture_requests(monkeypatch)
    result = await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        body_template={"when": "{{current_weekday}} {{current_time_Not/AZone}}"},
        credential_uuid=None,
        call_context_vars={},
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    assert requests == []
    assert result.outcome == "unavailable"


@pytest.mark.asyncio
async def test_unsupported_method_skips_the_request(monkeypatch):
    requests = _capture_requests(monkeypatch)
    result = await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        method="DELETE",
        credential_uuid=None,
        call_context_vars={},
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    assert requests == []
    assert result.outcome == "unavailable"


def test_start_node_rejects_unsupported_methods():
    with pytest.raises(ValidationError):
        StartCallNodeData(name="Start", prompt="Hi", pre_call_fetch_method="PUT")


@pytest.mark.asyncio
async def test_protected_headers_win_regardless_of_case(monkeypatch):
    requests = _capture_requests(monkeypatch)

    async def credential(uuid, organization_id):
        return object()

    monkeypatch.setattr(service.db_client, "get_credential_by_uuid", credential)
    monkeypatch.setattr(
        service, "build_auth_header", lambda c: {"Authorization": "Bearer real"}
    )
    await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        custom_headers=[
            {"key": "authorization", "value": "Bearer custom"},
            {"key": "idempotency-key", "value": "client-chosen"},
        ],
        credential_uuid="cred-uuid",
        call_context_vars={},
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    sent = requests[0].headers
    assert sent.get_list("authorization") == ["Bearer real"]
    assert sent.get_list("idempotency-key") == ["dograh-pre-call-51"]


@pytest.mark.asyncio
async def test_prefixed_placeholders_keep_their_types(monkeypatch):
    requests = _capture_requests(monkeypatch)
    await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        body_template={
            "campaign": "{{initial_context.id_campagna}}",
            "flags": "{{initial_context.flags}}",
            "zone": "{{initial_context.id_zona}}",
        },
        credential_uuid=None,
        call_context_vars=CAMPAIGN_ROW_CONTEXT,
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )

    assert json.loads(requests[0].content) == {
        "campaign": 77,
        "flags": {"vip": True},
        "zone": "Z 12",
    }


@pytest.mark.asyncio
async def test_default_body_omits_the_run_id_when_there_is_none(monkeypatch):
    requests = _capture_requests(monkeypatch)
    await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        credential_uuid=None,
        call_context_vars=CAMPAIGN_ROW_CONTEXT,
        workflow_id=7,
        organization_id=1,
    )

    request = requests[0]
    assert "workflow_run_id" not in json.loads(request.content)["call_inbound"]
    assert "Idempotency-Key" not in request.headers


def test_render_context_adds_only_declared_pre_call_variables():
    context = service._render_context({"id_zona": "Z"}, 7, 51)

    assert set(context) - {"id_zona"} <= PRE_CALL_FETCH_VARIABLES


@pytest.mark.asyncio
async def test_node_types_serve_scoped_platform_variables():
    response = await list_node_types(_user=None)

    assert set(response.platform_variables) == RUN_CONTEXT_VARIABLES
    assert set(response.pre_call_fetch_variables) == PRE_CALL_FETCH_VARIABLES
    # Browser test calls have no phone numbers, so prompts using them must
    # still be flagged; only the pre-call request fills them.
    assert "caller_number" not in response.platform_variables


def test_start_node_defaults_keep_legacy_request_shape():
    node = StartCallNodeData(name="Start", prompt="Hi")

    assert node.pre_call_fetch_method is None
    assert node.pre_call_fetch_headers is None
    assert node.pre_call_fetch_body is None


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_hook_keeps_model_overrides_separate_and_sends_stable_run_key(
    monkeypatch, nested
):
    response_data = {
        "initial_context": {"customer": "Jane", "model_overrides": {"injected": True}},
        "model_overrides": {"tts": {"settings": {"voice": "Alice"}}},
    }
    if nested:
        response_data = {"call_inbound": response_data}
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=response_data)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(service.httpx, "AsyncClient", lambda **kwargs: client)
    result = await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        credential_uuid=None,
        call_context_vars={
            "caller_number": "+15550001111",
            "called_number": "+15550002222",
        },
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )
    assert result.initial_context == {"customer": "Jane"}
    assert result.model_overrides == {"tts": {"settings": {"voice": "Alice"}}}
    assert result.outcome == "completed"
    assert requests[0].headers["Idempotency-Key"] == "dograh-pre-call-51"
    assert b'"workflow_run_id":51' in requests[0].content


@pytest.mark.asyncio
async def test_invalid_hook_model_envelope_is_carried_for_rejection_later(
    monkeypatch,
):
    """The fetch does not judge overrides; they are validated where applied."""
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"model_overrides": "invalid"})
        )
    )
    monkeypatch.setattr(service.httpx, "AsyncClient", lambda **kwargs: client)
    result = await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        credential_uuid=None,
        call_context_vars={},
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )
    assert result.outcome == "completed"
    assert result.model_overrides == "invalid"


@pytest.mark.asyncio
async def test_hook_timeout_preserves_best_effort_context_policy(monkeypatch):
    def timeout(request):
        raise httpx.ReadTimeout("timeout", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(timeout))
    monkeypatch.setattr(service.httpx, "AsyncClient", lambda **kwargs: client)
    result = await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        credential_uuid=None,
        call_context_vars={},
        workflow_id=7,
        workflow_run_id=51,
        organization_id=1,
    )
    assert result.outcome == "unavailable"
    assert result.model_overrides is None


class TestExtractInitialContext:
    """Tests for _extract_initial_context, the pre-call fetch response parser."""

    def test_initial_context_nested_under_call_inbound(self):
        """The canonical `initial_context` key nested under `call_inbound`."""
        response = {"call_inbound": {"initial_context": {"customer_name": "Jane"}}}
        assert _extract_initial_context(response) == {"customer_name": "Jane"}

    def test_initial_context_at_top_level(self):
        """The canonical `initial_context` key at the top level."""
        response = {"initial_context": {"customer_name": "Jane"}}
        assert _extract_initial_context(response) == {"customer_name": "Jane"}

    def test_legacy_dynamic_variables_nested(self):
        """The legacy `dynamic_variables` key still works nested under `call_inbound`."""
        response = {"call_inbound": {"dynamic_variables": {"customer_name": "Jane"}}}
        assert _extract_initial_context(response) == {"customer_name": "Jane"}

    def test_legacy_dynamic_variables_at_top_level(self):
        """The legacy `dynamic_variables` key still works at the top level."""
        response = {"dynamic_variables": {"customer_name": "Jane"}}
        assert _extract_initial_context(response) == {"customer_name": "Jane"}

    def test_initial_context_takes_precedence_over_legacy(self):
        """When both keys are present, `initial_context` wins."""
        response = {
            "call_inbound": {
                "initial_context": {"source": "new"},
                "dynamic_variables": {"source": "legacy"},
            }
        }
        assert _extract_initial_context(response) == {"source": "new"}

    def test_falls_back_to_legacy_when_initial_context_not_a_dict(self):
        """A non-dict `initial_context` falls back to `dynamic_variables`."""
        response = {
            "initial_context": None,
            "dynamic_variables": {"customer_name": "Jane"},
        }
        assert _extract_initial_context(response) == {"customer_name": "Jane"}

    def test_nested_values_preserved(self):
        """Nested objects pass through untouched for dot-notation access."""
        response = {
            "call_inbound": {
                "initial_context": {"customer": {"address": {"city": "LA"}}}
            }
        }
        assert _extract_initial_context(response) == {
            "customer": {"address": {"city": "LA"}}
        }

    def test_reserved_run_metadata_is_dropped(self):
        response = {
            "initial_context": {
                "customer_name": "Jane",
                "provider": "external-provider",
                "runtime_configuration": {"llm_model": "external-model"},
                "mps_correlation_id": "external-correlation-id",
            }
        }

        assert _extract_initial_context(response) == {"customer_name": "Jane"}

    def test_greeting_override_is_accepted_from_pre_call_fetch(self):
        response = {
            "initial_context": {
                "account_id": "ACC-123",
                "greeting_override": {
                    "type": "text",
                    "text": "Welcome back to account {{account_id}}",
                },
            }
        }

        assert _extract_initial_context(response) == response["initial_context"]

    def test_empty_when_no_known_keys(self):
        """A response with neither key yields an empty dict."""
        assert _extract_initial_context({"call_inbound": {"agent_id": 1}}) == {}

    def test_empty_when_call_inbound_missing(self):
        """No `call_inbound` and no top-level keys yields an empty dict."""
        assert _extract_initial_context({}) == {}

    def test_non_dict_vars_yield_empty(self):
        """A non-dict value under a known key yields an empty dict."""
        assert _extract_initial_context({"initial_context": "nope"}) == {}


@pytest.mark.asyncio
async def test_jinja_pre_call_body_renders_outside_event_loop(monkeypatch):
    import threading

    from api.utils import template_renderer

    loop_thread = threading.get_ident()
    render = template_renderer.render_isolated
    threads = []

    def record_render(*args, **kwargs):
        threads.append(threading.get_ident())
        return render(*args, **kwargs)

    monkeypatch.setattr(template_renderer, "render_isolated", record_render)
    requests = _capture_requests(monkeypatch)
    await service.execute_pre_call_fetch_result(
        url="https://hook.example/lookup",
        credential_uuid=None,
        call_context_vars={"amount": 5},
        workflow_id=7,
        organization_id=1,
        body_template={"value": "total {{ amount + 2 }}"},
    )
    assert json.loads(requests[0].content) == {"value": "total 7"}
    assert threads and loop_thread not in threads
