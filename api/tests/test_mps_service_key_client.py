import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from api.errors.failure import ErrorType
from api.errors.mps import MPSRequestRejectedError, MPSUnavailableError
from api.services import mps_service_key_client as mps_client_module
from api.services.mps_service_key_client import MPSServiceKeyClient

# MPS keys accounts by Stack team id; organization 42 is that team locally.
TEAM_ID = "0f7e6977-e728-4368-9e5f-72c97b293cfc"
DEPLOYMENT_ID = mps_client_module.DOGRAH_DEPLOYMENT_ID


@pytest.fixture(autouse=True)
def organization_team(monkeypatch):
    lookup = AsyncMock(return_value=SimpleNamespace(id=42, provider_id=TEAM_ID))
    monkeypatch.setattr(mps_client_module.db_client, "get_organization_by_id", lookup)
    return lookup


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self.request = object()

    def json(self):
        return self._payload


@pytest.mark.asyncio
@pytest.mark.parametrize("deployment_mode", ["oss", "saas"])
async def test_agent_builder_completion_owns_billing_and_model_selection(
    monkeypatch, deployment_mode
):
    requests = []
    response_body = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "reasoning_content": "Provider reasoning",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "provider_specific_fields": {"signature": "signature"},
                        }
                    ],
                }
            }
        ],
        "usage": {"total_tokens": 42},
    }

    def handle(request):
        requests.append(request)
        assert request.url.host == "mps.example"
        assert request.headers["Authorization"] == "Bearer org-service-key"
        assert "X-Secret-Key" not in request.headers
        assert "X-Organization-Id" not in request.headers
        assert request.url.path == "/api/v1/agent-builder/chat/completions"
        assert request.extensions["timeout"] == {
            "connect": 10,
            "read": 290,
            "write": 290,
            "pool": 290,
        }
        return httpx.Response(200, json=response_body)

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", deployment_mode)
    monkeypatch.setattr(
        mps_client_module, "DOGRAH_MPS_SECRET_KEY", "control-plane-secret"
    )
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: actual_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = MPSServiceKeyClient()
    client.base_url = "https://mps.example"
    messages = [{"role": "user", "content": "Hello"}]
    tools = [{"type": "function", "function": {"name": "list_node_types"}}]
    metadata = {
        "usage_context": "workflow_builder",
        "correlation_id": "untrusted",
        "mps_billing_version": "1",
    }

    result = await client.create_agent_builder_completion(
        service_key="org-service-key",
        messages=messages,
        max_tokens=8000,
        tools=tools,
        tool_choice="auto",
        metadata=metadata,
    )
    assert result == response_body
    assert len(requests) == 1
    assert json.loads(requests[-1].content) == {
        "messages": messages,
        "max_tokens": 8000,
        "tools": tools,
        "tool_choice": "auto",
        "stream": False,
        "metadata": {
            "usage_context": "workflow_builder",
        },
    }
    assert metadata["correlation_id"] == "untrusted"  # Caller input is not mutated.


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 503])
async def test_chat_completion_propagates_billing_failure_without_fallback(
    monkeypatch, status
):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path == "/api/v1/agent-builder/chat/completions"
        return httpx.Response(status, json={"detail": "Billing unavailable"})

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: actual_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    with pytest.raises(httpx.HTTPStatusError) as error:
        await MPSServiceKeyClient().create_agent_builder_completion(
            service_key="org-service-key",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=8000,
        )
    assert error.value.response.status_code == status
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_invoice_calls_name_the_team_and_acting_user(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/pdf"):
            return httpx.Response(200, content=b"%PDF-1.4")
        return httpx.Response(200, json={"payments": []})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: async_client(
            transport=httpx.MockTransport(handle),
            **kwargs,
        ),
    )
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(mps_client_module, "DOGRAH_MPS_SECRET_KEY", "mps-secret")
    client = MPSServiceKeyClient()

    payments = await client.list_payments(organization_id=42, created_by="stack-user")
    pdf = await client.get_invoice_pdf(
        organization_id=42, payment_order_id=200, created_by="stack-user"
    )

    assert payments == {"payments": []}
    assert pdf.content == b"%PDF-1.4"
    assert [request.url.path for request in requests] == [
        f"/api/v1/billing/teams/{TEAM_ID}/payments",
        f"/api/v1/billing/teams/{TEAM_ID}/invoices/200/pdf",
    ]
    for request in requests:
        assert request.method == "GET"
        assert request.headers["X-Stack-Team-Id"] == TEAM_ID
        assert request.headers["X-Created-By"] == "stack-user"
        assert request.headers["X-Secret-Key"] == "mps-secret"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_type", [None, "purchase", "credit"])
async def test_credit_ledger_forwards_filters_with_organization_auth(
    monkeypatch, entry_type
):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"ledger_entries": []})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: async_client(
            transport=httpx.MockTransport(handle),
            **kwargs,
        ),
    )
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(mps_client_module, "DOGRAH_MPS_SECRET_KEY", "mps-secret")
    filters = (
        dict(
            entry_type=entry_type,
            start_date=datetime(2026, 6, 1, tzinfo=UTC),
            end_date=datetime(2026, 7, 1, tzinfo=UTC),
        )
        if entry_type
        else {}
    )
    client = MPSServiceKeyClient()
    await client.get_credit_ledger(organization_id=42, page=2, limit=25, **filters)
    assert requests[0].headers["X-Stack-Team-Id"] == TEAM_ID
    assert "X-Organization-Id" not in requests[0].headers
    assert requests[0].headers["X-Secret-Key"] == "mps-secret"
    expected = {"page": "2", "limit": "25", "group_llm": "true"}
    if entry_type:
        expected.update(
            entry_type=entry_type,
            start_date="2026-06-01T00:00:00+00:00",
            end_date="2026-07-01T00:00:00+00:00",
        )
    assert dict(requests[0].url.params) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "deployment_mode",
        "organization_id",
        "created_by",
        "mps_secret",
        "expected_headers",
    ),
    [
        (
            "oss",
            None,
            "oss_123_11111111-1111-4111-8111-111111111111",
            None,
            {
                "Content-Type": "application/json",
                "X-Created-By": ("oss_123_11111111-1111-4111-8111-111111111111"),
            },
        ),
        (
            "saas",
            42,
            "11111111-1111-4111-8111-111111111111",
            "dograh-mps-secret",
            {
                "Content-Type": "application/json",
                "X-Secret-Key": "dograh-mps-secret",
                "X-Stack-Team-Id": TEAM_ID,
                "X-Created-By": "11111111-1111-4111-8111-111111111111",
            },
        ),
    ],
)
async def test_ensure_cloudonix_domain_uses_owner_scope_headers(
    monkeypatch,
    deployment_mode,
    organization_id,
    created_by,
    mps_secret,
    expected_headers,
):
    calls = []
    payload = {
        "provisioning_id": "11111111-1111-4111-8111-111111111111",
        "domain_name": "oss-dograh-11111111",
        "domain_uuid": "22222222-2222-4222-8222-222222222222",
        "bearer_token": "domain-bearer",
        "status": "ready",
    }

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def put(self, url, headers):
            calls.append((url, headers))
            return _Response(200, payload)

    monkeypatch.setattr(mps_client_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", deployment_mode)
    monkeypatch.setattr(mps_client_module, "DOGRAH_MPS_SECRET_KEY", mps_secret)
    client = MPSServiceKeyClient()

    assert (
        await client.ensure_cloudonix_domain(
            organization_id=organization_id,
            created_by=created_by,
        )
        == payload
    )
    assert calls == [
        (
            f"{client.base_url}/api/v1/cloudonix/domains/self",
            expected_headers,
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "status_code"),
    [
        (
            {
                "provisioning_id": "p-1",
                "auth_id": "SA123",
                "auth_token": "sub-token",
                "status": "ready",
            },
            200,
        ),
        # A 200 without the subaccount's credentials is as unusable as an error.
        ({"provisioning_id": "p-1", "auth_id": "SA123"}, 200),
        ({"detail": "Plivo is not configured for this deployment"}, 503),
    ],
)
async def test_ensure_plivo_subaccount_shares_the_managed_provisioning_contract(
    monkeypatch, payload, status_code
):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def put(self, url, headers):
            calls.append((url, headers))
            return _Response(status_code, payload)

    monkeypatch.setattr(mps_client_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(mps_client_module, "DOGRAH_MPS_SECRET_KEY", "dograh-mps-secret")
    client = MPSServiceKeyClient()
    client._stack_team_ids[42] = TEAM_ID

    if status_code == 200 and "auth_token" in payload:
        result = await client.ensure_plivo_subaccount(
            organization_id=42, created_by="u"
        )
        assert result == payload
    else:
        with pytest.raises(MPSUnavailableError):
            await client.ensure_plivo_subaccount(organization_id=42, created_by="u")

    assert calls == [
        (
            f"{client.base_url}/api/v1/plivo/subaccounts/self",
            {
                "Content-Type": "application/json",
                "X-Secret-Key": "dograh-mps-secret",
                "X-Stack-Team-Id": TEAM_ID,
                "X-Created-By": "u",
            },
        )
    ]


def test_validate_service_key_uses_bearer_self_usage(monkeypatch):
    calls = []

    class FakeClient:
        def __init__(self, timeout):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def get(self, url, headers):
            calls.append(("GET", url, headers))
            return _Response(200)

    monkeypatch.setattr("api.services.mps_service_key_client.httpx.Client", FakeClient)

    client = MPSServiceKeyClient()

    assert client.validate_service_key("mps_sk_paid") is True
    assert calls == [
        (
            "GET",
            f"{client.base_url}/api/v1/service-keys/usage/self",
            {
                "Authorization": "Bearer mps_sk_paid",
                "Content-Type": "application/json",
            },
        )
    ]


@pytest.mark.parametrize("status_code", [401, 403])
def test_validate_service_key_returns_false_only_for_auth_rejection(
    monkeypatch,
    status_code,
):
    emitted = []

    class FakeClient:
        def __init__(self, timeout):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def get(self, url, headers):
            return _Response(status_code)

    monkeypatch.setattr(mps_client_module.httpx, "Client", FakeClient)
    monkeypatch.setattr(
        mps_client_module,
        "log_failure",
        lambda failure, **context: emitted.append((failure, context)),
    )

    assert MPSServiceKeyClient().validate_service_key("mps_sk_invalid") is False
    assert emitted == []


def test_validate_service_key_classifies_mps_http_failure(monkeypatch):
    emitted = []

    class FakeClient:
        def __init__(self, timeout):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def get(self, url, headers):
            return _Response(503, text="upstream unavailable")

    monkeypatch.setattr(mps_client_module.httpx, "Client", FakeClient)
    monkeypatch.setattr(
        mps_client_module,
        "log_failure",
        lambda failure, **context: emitted.append((failure, context)),
    )

    with pytest.raises(MPSUnavailableError) as exc_info:
        MPSServiceKeyClient().validate_service_key(
            "mps_sk_secret",
            organization_id=42,
            created_by="provider-123",
        )

    assert exc_info.value.status_code == 503
    assert len(emitted) == 1
    failure, context = emitted[0]
    assert failure.type == ErrorType.SYSTEM_ERROR
    assert failure.code == "dograh-503"
    assert failure.provider == "dograh"
    assert failure.error_owner.value == "operator"
    assert "mps_sk_secret" not in failure.internal_message
    assert context == {
        "organization_id": 42,
        "operation": "validate_service_key",
    }


def test_validate_service_key_classifies_mps_connection_failure(monkeypatch):
    emitted = []
    request_error = httpx.ConnectError(
        "All connection attempts failed",
        request=httpx.Request("GET", "https://services.dograh.com"),
    )

    class FakeClient:
        def __init__(self, timeout):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def get(self, url, headers):
            raise request_error

    monkeypatch.setattr(mps_client_module.httpx, "Client", FakeClient)
    monkeypatch.setattr(
        mps_client_module,
        "log_failure",
        lambda failure, **context: emitted.append((failure, context)),
    )

    with pytest.raises(MPSUnavailableError) as exc_info:
        MPSServiceKeyClient().validate_service_key(
            "mps_sk_secret",
            organization_id=42,
        )

    assert exc_info.value.__cause__ is request_error
    assert len(emitted) == 1
    failure, context = emitted[0]
    assert failure.type == ErrorType.SYSTEM_ERROR
    assert failure.code == "dograh-connection"
    assert failure.retryable is True
    assert context == {
        "organization_id": 42,
        "operation": "validate_service_key",
    }


@pytest.mark.asyncio
async def test_pricing_and_voice_failures_each_emit_one_classified_record(monkeypatch):
    emitted = []
    responses = [_Response(502), _Response(503)]

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, headers, params=None):
            return responses.pop(0)

    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(mps_client_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(
        mps_client_module,
        "log_failure",
        lambda failure, **context: emitted.append((failure, context)),
    )
    client = MPSServiceKeyClient()

    with pytest.raises(MPSUnavailableError):
        await client.get_billing_pricing(42)
    with pytest.raises(MPSUnavailableError):
        await client.get_voices(provider="cartesia", organization_id=42)

    assert len(emitted) == 2
    pricing_failure, pricing_context = emitted[0]
    voice_failure, voice_context = emitted[1]
    assert pricing_failure.code == "dograh-502"
    assert pricing_context == {
        "organization_id": 42,
        "operation": "get_billing_pricing",
    }
    assert voice_failure.code == "dograh-503"
    assert voice_context == {
        "organization_id": 42,
        "operation": "get_voices",
        "requested_provider": "cartesia",
    }


@pytest.mark.asyncio
async def test_check_service_key_usage_uses_bearer_self_usage(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, headers):
            calls.append(("GET", url, headers))
            return _Response(
                200,
                {"total_credits_used": 12.5, "remaining_credits": 87.5},
            )

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )

    client = MPSServiceKeyClient()

    assert await client.check_service_key_usage("mps_sk_paid") == {
        "total_credits_used": 12.5,
        "remaining_credits": 87.5,
    }
    assert calls[0] == (
        "GET",
        f"{client.base_url}/api/v1/service-keys/usage/self",
        {
            "Authorization": "Bearer mps_sk_paid",
            "Content-Type": "application/json",
        },
    )


@pytest.mark.asyncio
async def test_create_correlation_id_uses_bearer_auth(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, json, headers):
            calls.append(("POST", url, json, headers))
            return _Response(200, {"correlation_id": "mps-corr-123"})

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )

    client = MPSServiceKeyClient()

    assert await client.create_correlation_id(
        service_key="mps_sk_paid",
        workflow_run_id=42,
    ) == {"correlation_id": "mps-corr-123"}
    assert calls == [
        (
            "POST",
            f"{client.base_url}/api/v1/service-keys/correlation-id/self",
            {"deployment_id": DEPLOYMENT_ID, "workflow_run_id": 42},
            {
                "Authorization": "Bearer mps_sk_paid",
                "Content-Type": "application/json",
            },
        )
    ]


@pytest.mark.asyncio
async def test_authorize_workflow_run_start_uses_hosted_org_auth(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, json, headers):
            calls.append(("POST", url, json, headers))
            return _Response(
                200,
                {
                    "allowed": True,
                    "billing_mode": "v2",
                    "remaining_credits": "25.0000",
                    "correlation_id": "mps-corr-123",
                },
            )

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )
    monkeypatch.setattr("api.services.mps_service_key_client.DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        "api.services.mps_service_key_client.DOGRAH_MPS_SECRET_KEY", "mps-secret"
    )

    client = MPSServiceKeyClient()

    assert await client.authorize_workflow_run_start(
        organization_id=42,
        workflow_run_id=88,
        service_key="mps_sk_paid",
        require_correlation_id=True,
        minimum_credits=0.1,
        metadata={"workflow_id": 7},
        created_by="provider-123",
    ) == {
        "allowed": True,
        "billing_mode": "v2",
        "remaining_credits": "25.0000",
        "correlation_id": "mps-corr-123",
    }
    assert calls == [
        (
            "POST",
            f"{client.base_url}/api/v1/billing/teams/{TEAM_ID}/run-authorization",
            {
                "workflow_run_id": 88,
                "deployment_id": DEPLOYMENT_ID,
                "service_key": "mps_sk_paid",
                "require_correlation_id": True,
                "minimum_credits": 0.1,
                "metadata": {"workflow_id": 7},
            },
            {
                "Content-Type": "application/json",
                "X-Secret-Key": "mps-secret",
                "X-Stack-Team-Id": TEAM_ID,
                "X-Created-By": "provider-123",
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id", [None, "org_oss_old", "invalid-team"])
@pytest.mark.parametrize("operation", ["balance", "create", "list", "get", "archive"])
async def test_hosted_calls_reject_missing_stack_team_before_sending(
    monkeypatch, organization_team, provider_id, operation
):
    organization_team.return_value = SimpleNamespace(id=42, provider_id=provider_id)
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = MPSServiceKeyClient()
    operations = {
        "balance": lambda: client.ensure_billing_account_v2(organization_id=42),
        "create": lambda: client.create_service_key(
            "test", organization_id=42, created_by="actor"
        ),
        "list": lambda: client.get_service_keys(organization_id=42),
        "get": lambda: client.get_service_key_by_id(1, organization_id=42),
        "archive": lambda: client.archive_service_key(1, organization_id=42),
    }
    with pytest.raises(HTTPException) as error:
        await operations[operation]()
    assert error.value.status_code == 400
    assert "Stack team" in error.value.detail
    assert requests == []


@pytest.mark.asyncio
async def test_missing_organization_can_be_resolved_on_retry(
    monkeypatch, organization_team
):
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    organization_team.side_effect = [None, SimpleNamespace(id=42, provider_id=TEAM_ID)]
    client = MPSServiceKeyClient()
    with pytest.raises(HTTPException) as error:
        await client._stack_team_id(42)
    assert error.value.status_code == 404
    assert await client._stack_team_id(42) == TEAM_ID
    assert await client._stack_team_id(42) == TEAM_ID
    assert organization_team.await_count == 2


@pytest.mark.asyncio
async def test_hosted_management_requires_selected_organization(monkeypatch):
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    with pytest.raises(HTTPException) as error:
        await MPSServiceKeyClient().get_service_keys()
    assert error.value.status_code == 400
    assert error.value.detail == "No organization selected"


@pytest.mark.asyncio
async def test_hosted_key_requests_only_send_stack_team_identity(monkeypatch):
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(mps_client_module, "DOGRAH_MPS_SECRET_KEY", "test-secret")
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=[] if request.method == "GET" else {"id": 1})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = MPSServiceKeyClient()
    await client.create_service_key("test", organization_id=42, created_by="actor")
    await client.get_service_keys(organization_id=42)
    payload = json.loads(requests[0].content)
    assert payload["stack_team_id"] == TEAM_ID
    assert "organization_id" not in payload
    assert dict(requests[1].url.params) == {"stack_team_id": TEAM_ID}
    assert all(request.headers["X-Stack-Team-Id"] == TEAM_ID for request in requests)
    assert all("X-Organization-Id" not in request.headers for request in requests)


@pytest.mark.asyncio
async def test_authorize_service_key_run_start_uses_bearer_auth(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, json, headers):
            calls.append(("POST", url, json, headers))
            return _Response(
                200,
                {
                    "allowed": True,
                    "remaining_credits": "25.0000",
                    "correlation_id": "mps-corr-123",
                },
            )

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )

    client = MPSServiceKeyClient()

    assert await client.authorize_service_key_run_start(
        service_key="mps_sk_paid",
        workflow_run_id=88,
        require_correlation_id=True,
        minimum_credits=0.1,
        metadata={"workflow_id": 7},
    ) == {
        "allowed": True,
        "remaining_credits": "25.0000",
        "correlation_id": "mps-corr-123",
    }
    assert calls == [
        (
            "POST",
            f"{client.base_url}/api/v1/service-keys/run-authorization/self",
            {
                "workflow_run_id": 88,
                "deployment_id": DEPLOYMENT_ID,
                "require_correlation_id": True,
                "minimum_credits": 0.1,
                "metadata": {"workflow_id": 7},
            },
            {
                "Authorization": "Bearer mps_sk_paid",
                "Content-Type": "application/json",
            },
        )
    ]


@pytest.mark.asyncio
async def test_ensure_billing_account_v2_uses_balance_endpoint(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, headers):
            calls.append(("GET", url, headers))
            return _Response(
                200,
                {
                    "id": 7,
                    "organization_id": 42,
                    "billing_mode": "v2",
                    "cached_balance_credits": "0.0000",
                    "currency": "USD",
                },
            )

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )
    monkeypatch.setattr("api.services.mps_service_key_client.DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        "api.services.mps_service_key_client.DOGRAH_MPS_SECRET_KEY", "mps-secret"
    )

    client = MPSServiceKeyClient()

    assert await client.ensure_billing_account_v2(
        organization_id=42,
        created_by="provider-123",
    ) == {
        "id": 7,
        "organization_id": 42,
        "billing_mode": "v2",
        "cached_balance_credits": "0.0000",
        "currency": "USD",
    }
    assert calls == [
        (
            "GET",
            f"{client.base_url}/api/v1/billing/teams/{TEAM_ID}/balance",
            {
                "Content-Type": "application/json",
                "X-Secret-Key": "mps-secret",
                "X-Stack-Team-Id": TEAM_ID,
                "X-Created-By": "provider-123",
            },
        )
    ]


@pytest.mark.asyncio
async def test_get_billing_pricing_uses_hosted_organization_auth(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, headers):
            calls.append(("GET", url, headers))
            return _Response(
                200,
                {
                    "organization_id": 42,
                    "platform_usage": {"price_per_minute": 0.01},
                    "dograh_model": {"price_per_minute": 0.07},
                },
            )

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )
    monkeypatch.setattr("api.services.mps_service_key_client.DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        "api.services.mps_service_key_client.DOGRAH_MPS_SECRET_KEY", "mps-secret"
    )

    client = MPSServiceKeyClient()

    assert await client.get_billing_pricing(42) == {
        "organization_id": 42,
        "platform_usage": {"price_per_minute": 0.01},
        "dograh_model": {"price_per_minute": 0.07},
    }
    assert calls == [
        (
            "GET",
            f"{client.base_url}/api/v1/billing/teams/{TEAM_ID}/pricing",
            {
                "Content-Type": "application/json",
                "X-Secret-Key": "mps-secret",
                "X-Stack-Team-Id": TEAM_ID,
            },
        )
    ]


@pytest.mark.asyncio
async def test_get_credit_ledger_sends_page_and_limit(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, params, headers):
            calls.append(("GET", url, params, headers))
            return _Response(
                200,
                {
                    "account": {"organization_id": 42},
                    "ledger_entries": [],
                    "total_count": 0,
                    "page": 3,
                    "limit": 25,
                    "total_pages": 0,
                },
            )

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )
    monkeypatch.setattr("api.services.mps_service_key_client.DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        "api.services.mps_service_key_client.DOGRAH_MPS_SECRET_KEY", "mps-secret"
    )

    client = MPSServiceKeyClient()

    assert await client.get_credit_ledger(
        organization_id=42,
        page=3,
        limit=25,
    ) == {
        "account": {"organization_id": 42},
        "ledger_entries": [],
        "total_count": 0,
        "page": 3,
        "limit": 25,
        "total_pages": 0,
    }
    assert calls == [
        (
            "GET",
            f"{client.base_url}/api/v1/billing/teams/{TEAM_ID}/ledger",
            {"page": 3, "limit": 25, "group_llm": "true"},
            {
                "Content-Type": "application/json",
                "X-Secret-Key": "mps-secret",
                "X-Stack-Team-Id": TEAM_ID,
            },
        )
    ]


@pytest.mark.asyncio
async def test_report_platform_usage_uses_hosted_secret_auth(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, json, headers):
            calls.append(("POST", url, json, headers))
            return _Response(200, {"metered": True})

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )
    monkeypatch.setattr("api.services.mps_service_key_client.DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        "api.services.mps_service_key_client.DOGRAH_MPS_SECRET_KEY", "mps-secret"
    )

    client = MPSServiceKeyClient()

    assert await client.report_platform_usage(
        organization_id=42,
        correlation_id="mps-corr-123",
        workflow_run_id=123,
        metadata={"source": "workflow_run_completion"},
    ) == {"metered": True}
    assert calls == [
        (
            "POST",
            f"{client.base_url}/api/v1/billing/teams/{TEAM_ID}/platform-usage",
            {
                "deployment_id": DEPLOYMENT_ID,
                "correlation_id": "mps-corr-123",
                "workflow_run_id": 123,
                "metadata": {"source": "workflow_run_completion"},
            },
            {
                "Content-Type": "application/json",
                "X-Secret-Key": "mps-secret",
                "X-Stack-Team-Id": TEAM_ID,
            },
        )
    ]


@pytest.mark.asyncio
async def test_report_platform_usage_sends_duration_without_correlation(monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, json, headers):
            calls.append(("POST", url, json, headers))
            return _Response(200, {"metered": True})

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )
    monkeypatch.setattr("api.services.mps_service_key_client.DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        "api.services.mps_service_key_client.DOGRAH_MPS_SECRET_KEY", "mps-secret"
    )

    client = MPSServiceKeyClient()

    assert await client.report_platform_usage(
        organization_id=42,
        duration_seconds=87.0,
        workflow_run_id=123,
        metadata={"source": "workflow_run_completion"},
    ) == {"metered": True}
    assert calls == [
        (
            "POST",
            f"{client.base_url}/api/v1/billing/teams/{TEAM_ID}/platform-usage",
            {
                "deployment_id": DEPLOYMENT_ID,
                "duration_seconds": 87.0,
                "workflow_run_id": 123,
                "metadata": {"source": "workflow_run_completion"},
            },
            {
                "Content-Type": "application/json",
                "X-Secret-Key": "mps-secret",
                "X-Stack-Team-Id": TEAM_ID,
            },
        )
    ]


def _managed_numbers_client(monkeypatch, response):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def request(self, method, url, headers, params=None, json=None):
            calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "params": params,
                    "json": json,
                    "timeout": self.timeout,
                }
            )
            if isinstance(response, Exception):
                raise response
            return response

    monkeypatch.setattr(mps_client_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(mps_client_module, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(mps_client_module, "DOGRAH_MPS_SECRET_KEY", "dograh-mps-secret")
    client = MPSServiceKeyClient()
    client._stack_team_ids[42] = TEAM_ID
    return client, calls


@pytest.mark.asyncio
async def test_buy_managed_number_sends_the_tenant_number_key_and_provider_params(
    monkeypatch,
):
    rental = {"rental_id": "r-1", "number": "+14155550100", "status": "active"}
    client, calls = _managed_numbers_client(monkeypatch, _Response(201, rental))

    result = await client.buy_managed_number(
        "plivo",
        organization_id=42,
        created_by="u",
        number="+14155550100",
        idempotency_key="key-123456",
        params={"app_id": "app-1"},
    )

    assert result == rental
    [call] = calls
    assert call["method"] == "POST"
    assert call["url"] == f"{client.base_url}/api/v1/telephony/plivo/numbers"
    assert call["headers"]["X-Stack-Team-Id"] == TEAM_ID
    assert call["json"] == {
        "number": "+14155550100",
        "idempotency_key": "key-123456",
        "params": {"app_id": "app-1"},
    }
    # A buy that times out early leaves the customer looking at an error for
    # a number that was bought.
    assert call["timeout"].read >= 30


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 402, 404, 409])
async def test_customer_refusals_carry_mps_message(monkeypatch, status_code):
    detail = {"error": "insufficient_credits", "message": "Add credits to buy."}
    client, _ = _managed_numbers_client(
        monkeypatch, _Response(status_code, {"detail": detail})
    )

    with pytest.raises(MPSRequestRejectedError) as raised:
        await client.search_managed_numbers(
            "plivo",
            organization_id=42,
            created_by="u",
            country_iso="US",
            number_type="local",
        )

    assert raised.value.status_code == status_code
    assert raised.value.code == "insufficient_credits"
    assert raised.value.message == "Add credits to buy."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "should_log"),
    [
        pytest.param(_Response(401, {"detail": "bad secret"}), True, id="auth"),
        pytest.param(
            _Response(503, {"detail": {"error": "x", "message": "y"}}),
            True,
            id="outage",
        ),
        pytest.param(httpx.ReadTimeout("timeout"), True, id="timeout"),
        pytest.param(httpx.ConnectError("down"), True, id="unreachable"),
        pytest.param(
            httpx.Response(409, json=["unexpected"]), True, id="non-object-refusal"
        ),
        pytest.param(httpx.Response(402, json=None), True, id="empty-refusal"),
        pytest.param(httpx.Response(200, text="not json"), True, id="invalid-json"),
        pytest.param(
            _Response(409, {"detail": "no message"}), True, id="missing-message"
        ),
        pytest.param(
            _Response(201, {"rental_id": "r-1"}), False, id="incomplete-rental"
        ),
    ],
)
async def test_everything_else_is_an_mps_outage(monkeypatch, response, should_log):
    client, _ = _managed_numbers_client(monkeypatch, response)

    log = Mock()
    monkeypatch.setattr(mps_client_module, "_log_mps_dependency_failure", log)
    with pytest.raises(MPSUnavailableError):
        await client.buy_managed_number(
            "plivo",
            organization_id=42,
            created_by="u",
            number="+14155550100",
            idempotency_key="key-123456",
            params={},
        )
    if should_log:
        log.assert_called_once()
        assert log.call_args.kwargs == {
            "operation": "buy_managed_number",
            "organization_id": 42,
        }
    else:
        log.assert_not_called()


def _fake_pricing_client(monkeypatch, response):
    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, headers):
            calls.append((url, headers))
            if isinstance(response, Exception):
                raise response
            return response

    monkeypatch.setattr(
        "api.services.mps_service_key_client.httpx.AsyncClient", FakeAsyncClient
    )
    return calls


@pytest.mark.asyncio
async def test_service_key_pricing_authenticates_with_the_key_alone(monkeypatch):
    pricing = {"dograh_model": {"price_per_minute": "0.04"}}
    calls = _fake_pricing_client(monkeypatch, _Response(200, pricing))
    monkeypatch.setattr("api.services.mps_service_key_client.DEPLOYMENT_MODE", "oss")

    result = await MPSServiceKeyClient().get_service_key_pricing("mps_sk_connected")

    assert result == pricing
    [(url, headers)] = calls
    assert url.endswith("/api/v1/billing/pricing/self")
    assert headers == {"Authorization": "Bearer mps_sk_connected"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403, 404])
async def test_service_key_pricing_is_none_when_mps_will_not_price_the_key(
    monkeypatch, status_code
):
    _fake_pricing_client(monkeypatch, _Response(status_code))

    assert await MPSServiceKeyClient().get_service_key_pricing("mps_sk_old") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [_Response(500), httpx.ConnectError("down")])
async def test_service_key_pricing_reports_mps_outages(monkeypatch, response):
    _fake_pricing_client(monkeypatch, response)

    with pytest.raises(MPSUnavailableError):
        await MPSServiceKeyClient().get_service_key_pricing("mps_sk_connected")


@pytest.mark.asyncio
async def test_managed_call_reports_only_identity(monkeypatch):
    client, calls = _managed_numbers_client(
        monkeypatch, _Response(200, {"status": "settled"})
    )
    await client.settle_managed_call("plivo", 42, "call-id", 123)
    [call] = calls
    assert call["method"] == "POST"
    assert (
        call["url"] == f"{client.base_url}/api/v1/telephony/plivo/calls/call-id/settle"
    )
    assert call["headers"]["X-Stack-Team-Id"] == TEAM_ID
    assert call["json"] is None
    assert call["params"] == {"workflow_run_id": 123}


@pytest.mark.asyncio
async def test_managed_call_retries_are_bounded(monkeypatch):
    from arq import Retry

    from api.tasks import managed_calls

    async def unavailable(*args):
        raise RuntimeError("unrated")

    monkeypatch.setattr(
        managed_calls.mps_service_key_client, "settle_managed_call", unavailable
    )
    for attempt, delay in enumerate((5, 15, 30, 60), 1):
        with pytest.raises(Retry) as retry:
            await managed_calls.settle_managed_call(
                {"job_try": attempt}, "plivo", 42, "call-id"
            )
        assert retry.value.defer_score == delay * 1000
    with pytest.raises(RuntimeError):
        await managed_calls.settle_managed_call({"job_try": 5}, "plivo", 42, "call-id")


@pytest.mark.asyncio
async def test_managed_call_job_forwards_run_id(monkeypatch):
    from api.tasks import managed_calls

    settle = AsyncMock()
    monkeypatch.setattr(
        managed_calls.mps_service_key_client, "settle_managed_call", settle
    )
    await managed_calls.settle_managed_call({"job_try": 1}, "plivo", 42, "call-id", 123)
    settle.assert_awaited_once_with("plivo", 42, "call-id", 123)
