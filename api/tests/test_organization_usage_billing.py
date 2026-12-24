from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.routes import organization_usage
from api.services.auth.depends import get_user


@pytest.fixture(autouse=True)
def no_connected_account(monkeypatch):
    """Workspaces here never ran the connect flow unless a test says so."""
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "find_connected_account",
        AsyncMock(return_value=None),
    )


@pytest.mark.asyncio
async def test_get_billing_credits_oss_uses_configured_account_key(monkeypatch):
    monkeypatch.setattr(organization_usage, "DEPLOYMENT_MODE", "oss")
    get_usage = AsyncMock(
        return_value={"total_credits_used": 12.5, "remaining_credits": 487.5}
    )
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "check_service_key_usage",
        get_usage,
    )
    resolve_key = AsyncMock(return_value="mps_sk_connected")
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "find_runtime_service_key",
        resolve_key,
    )
    legacy = AsyncMock()
    monkeypatch.setattr(
        organization_usage.mps_service_key_client, "get_usage_by_created_by", legacy
    )

    user = SimpleNamespace(provider_id="oss-local-user", selected_organization_id=42)

    response = await organization_usage.get_billing_credits(
        page=1,
        limit=50,
        user=user,
    )

    resolve_key.assert_awaited_once_with(42)
    get_usage.assert_awaited_once_with("mps_sk_connected")
    legacy.assert_not_awaited()
    assert response.total_credits_used == 12.5
    assert response.remaining_credits == 487.5
    assert response.total_quota == 500.0
    assert response.ledger_entries == []


@pytest.mark.asyncio
async def test_oss_balance_is_the_connected_account_not_the_configured_key(monkeypatch):
    client = organization_usage.mps_service_key_client
    monkeypatch.setattr(
        client,
        "find_connected_account",
        AsyncMock(
            return_value={"service_key": "mps_sk_connected", "team_name": "Acme"}
        ),
    )
    runtime = AsyncMock(return_value="mps_sk_pasted")
    monkeypatch.setattr(client, "find_runtime_service_key", runtime)
    get_usage = AsyncMock(
        return_value={"total_credits_used": 1.0, "remaining_credits": 9.0}
    )
    monkeypatch.setattr(client, "check_service_key_usage", get_usage)

    response = await organization_usage._oss_mps_credits_response(
        SimpleNamespace(selected_organization_id=42)
    )

    get_usage.assert_awaited_once_with("mps_sk_connected")
    runtime.assert_not_awaited()
    assert response.remaining_credits == 9.0
    assert response.connected_account is True
    assert response.connected_account_name == "Acme"


@pytest.mark.asyncio
async def test_unconnected_oss_has_no_invented_trial_credits(monkeypatch):
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "find_runtime_service_key",
        AsyncMock(return_value=None),
    )
    response = await organization_usage._oss_mps_credits_response(
        SimpleNamespace(selected_organization_id=42)
    )
    assert response.total_quota == 0 and response.remaining_credits == 0


def _usage_refused(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://services.example/usage")
    return httpx.HTTPStatusError(
        "refused",
        request=request,
        response=httpx.Response(status_code, request=request),
    )


@pytest.mark.asyncio
async def test_oss_rejected_pasted_key_reads_as_not_connected(monkeypatch):
    client = organization_usage.mps_service_key_client
    monkeypatch.setattr(
        client, "find_runtime_service_key", AsyncMock(return_value="mps_sk_old")
    )
    monkeypatch.setattr(
        client, "check_service_key_usage", AsyncMock(side_effect=_usage_refused(401))
    )
    response = await organization_usage._oss_mps_credits_response(
        SimpleNamespace(selected_organization_id=42)
    )
    assert response.connected_account is False and response.total_quota == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "account, status_code",
    [(None, 503), ({"service_key": "mps_sk_account", "team_name": "Acme"}, 401)],
)
async def test_oss_other_balance_failures_stay_errors(
    monkeypatch, account, status_code
):
    client = organization_usage.mps_service_key_client
    monkeypatch.setattr(
        client, "find_connected_account", AsyncMock(return_value=account)
    )
    monkeypatch.setattr(
        client, "find_runtime_service_key", AsyncMock(return_value="mps_sk_old")
    )
    monkeypatch.setattr(
        client,
        "check_service_key_usage",
        AsyncMock(side_effect=_usage_refused(status_code)),
    )
    with pytest.raises(httpx.HTTPStatusError):
        await organization_usage._oss_mps_credits_response(
            SimpleNamespace(selected_organization_id=42)
        )


@pytest.mark.asyncio
async def test_oss_balance_failure_does_not_fall_back_to_anonymous_quota(monkeypatch):
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "find_runtime_service_key",
        AsyncMock(return_value="mps_sk_connected"),
    )
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "check_service_key_usage",
        AsyncMock(side_effect=ConnectionError("MPS down")),
    )
    with pytest.raises(ConnectionError):
        await organization_usage._oss_mps_credits_response(
            SimpleNamespace(selected_organization_id=42)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "timezone", "start_at", "end_at"),
    [
        (None, "UTC", None, None),
        (
            date(2026, 3, 8),
            "America/Los_Angeles",
            "2026-03-08T08:00:00+00:00",
            "2026-03-09T07:00:00+00:00",
        ),
        (
            date(2026, 11, 1),
            "America/Los_Angeles",
            "2026-11-01T07:00:00+00:00",
            "2026-11-02T08:00:00+00:00",
        ),
        (
            date(2026, 6, 12),
            "Asia/Kolkata",
            "2026-06-11T18:30:00+00:00",
            "2026-06-12T18:30:00+00:00",
        ),
    ],
)
async def test_get_billing_credits_pages_hosted_ledger(
    monkeypatch, day, timezone, start_at, end_at
):
    monkeypatch.setattr(organization_usage, "DEPLOYMENT_MODE", "saas")
    get_ledger = AsyncMock(
        return_value={
            "account": {
                "id": 7,
                "organization_id": 42,
                "billing_mode": "v2",
                "cached_balance_credits": 250,
                "currency": "USD",
            },
            "ledger_entries": [
                {
                    "id": 99,
                    "entry_type": "grant",
                    "origin": "account_creation",
                    "credits_delta": 250,
                    "balance_after": 250,
                    "created_at": "2026-06-12T00:00:00Z",
                }
            ],
            "total_debits_credits": 75,
            "total_count": 101,
            "page": 3,
            "limit": 25,
            "total_pages": 5,
        }
    )
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "get_credit_ledger",
        get_ledger,
    )

    user = SimpleNamespace(
        provider_id="provider-123",
        selected_organization_id=42,
    )

    response = await organization_usage.get_billing_credits(
        page=3,
        limit=25,
        user=user,
        entry_type="credit",
        start_date=day,
        end_date=day,
        timezone=timezone,
    )

    get_ledger.assert_awaited_once_with(
        organization_id=42,
        page=3,
        limit=25,
        created_by="provider-123",
        entry_type="credit",
        start_date=datetime.fromisoformat(start_at) if start_at else None,
        end_date=datetime.fromisoformat(end_at) if end_at else None,
    )
    assert response.total_credits_used == 75
    assert response.total_count == 101
    assert response.page == 3
    assert response.limit == 25
    assert response.total_pages == 5
    assert response.ledger_entries[0].id == 99


@pytest.mark.parametrize(
    "query",
    [
        {"entry_type": "invalid"},
        {"start_date": "not-a-date"},
        {"start_date": "2026-07-01", "end_date": "2026-06-01"},
        {"end_date": "9999-12-31"},
    ],
)
def test_invalid_billing_filters_return_422(monkeypatch, query):
    monkeypatch.setattr(organization_usage, "DEPLOYMENT_MODE", "saas")
    get_ledger = AsyncMock()
    monkeypatch.setattr(
        organization_usage.mps_service_key_client, "get_credit_ledger", get_ledger
    )
    app = FastAPI()
    app.include_router(organization_usage.router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        provider_id="provider-123",
        selected_organization_id=42,
    )
    with TestClient(app) as client:
        assert (
            client.get("/organizations/billing/credits", params=query).status_code
            == 422
        )
    get_ledger.assert_not_awaited()


@pytest.mark.parametrize("timezone", ["Not/A_Zone", "../UTC"])
def test_unresolvable_billing_timezone_falls_back_to_utc(monkeypatch, timezone):
    monkeypatch.setattr(organization_usage, "DEPLOYMENT_MODE", "saas")
    get_ledger = AsyncMock(
        return_value={
            "account": {
                "id": 7,
                "organization_id": 42,
                "billing_mode": "v2",
                "cached_balance_credits": 250,
                "currency": "USD",
            },
            "ledger_entries": [],
        }
    )
    monkeypatch.setattr(
        organization_usage.mps_service_key_client, "get_credit_ledger", get_ledger
    )
    app = FastAPI()
    app.include_router(organization_usage.router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        provider_id="provider-123", selected_organization_id=42
    )

    with TestClient(app) as client:
        response = client.get(
            "/organizations/billing/credits",
            params={
                "timezone": timezone,
                "start_date": "2026-09-30",
                "end_date": "2026-09-30",
            },
        )

    assert response.status_code == 200
    assert response.json()["remaining_credits"] == 250
    get_ledger.assert_awaited_once_with(
        organization_id=42,
        page=1,
        limit=50,
        created_by="provider-123",
        entry_type=None,
        start_date=datetime.fromisoformat("2026-09-30T00:00:00+00:00"),
        end_date=datetime.fromisoformat("2026-10-01T00:00:00+00:00"),
    )


def _billing_client(monkeypatch, mode="saas", organization_id=42, **mps_methods):
    monkeypatch.setattr(organization_usage, "DEPLOYMENT_MODE", mode)
    for name, method in mps_methods.items():
        monkeypatch.setattr(organization_usage.mps_service_key_client, name, method)
    app = FastAPI()
    app.include_router(organization_usage.router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        provider_id="provider-123", selected_organization_id=organization_id
    )
    return TestClient(app)


async def test_oss_purchase_uses_configured_service_key_account(monkeypatch):
    monkeypatch.setattr(organization_usage, "DEPLOYMENT_MODE", "oss")
    purchase = AsyncMock(
        return_value={"checkout_url": "https://checkout.dograh.com/?session=short"}
    )
    hosted = AsyncMock()
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "create_service_key_purchase_url",
        purchase,
    )
    monkeypatch.setattr(
        organization_usage.mps_service_key_client, "create_credit_purchase_url", hosted
    )
    response = await organization_usage.create_mps_credit_purchase_url(
        user=SimpleNamespace(selected_organization_id=42)
    )
    assert response.checkout_url.startswith("https://checkout.dograh.com/")
    purchase.assert_awaited_once_with(42)
    hosted.assert_not_awaited()


async def test_oss_purchase_without_models_keeps_actionable_error(monkeypatch):
    monkeypatch.setattr(organization_usage, "DEPLOYMENT_MODE", "oss")
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "create_service_key_purchase_url",
        AsyncMock(side_effect=HTTPException(400, "Connect models first")),
    )
    with pytest.raises(HTTPException) as error:
        await organization_usage.create_mps_credit_purchase_url(
            user=SimpleNamespace(selected_organization_id=42)
        )
    assert error.value.status_code == 400
    assert error.value.detail == "Connect models first"


def test_billing_payments_lists_mps_payments(monkeypatch):
    payment = {
        "payment_order_id": 200,
        "paid_at": "2026-10-26T09:30:00Z",
        "amount_minor": 5000,
        "currency": "USD",
        "gateway_payment_id": "pay_123",
        "invoice_number": "DC-2627-102",
        "invoice_status": "issued",
    }
    list_payments = AsyncMock(return_value={"payments": [payment]})
    with _billing_client(monkeypatch, list_payments=list_payments) as client:
        response = client.get("/organizations/billing/payments")

    assert response.status_code == 200
    assert response.json() == {"payments": [payment]}
    list_payments.assert_awaited_once_with(
        organization_id=42, created_by="provider-123"
    )


def test_invoice_pdf_is_passed_through_from_mps(monkeypatch):
    pdf = httpx.Response(
        200,
        content=b"%PDF-1.4 test",
        headers={"content-disposition": 'attachment; filename="DC-2627-102.pdf"'},
    )
    get_invoice_pdf = AsyncMock(return_value=pdf)
    with _billing_client(monkeypatch, get_invoice_pdf=get_invoice_pdf) as client:
        response = client.get("/organizations/billing/invoices/200/pdf")

    assert response.status_code == 200
    assert response.content == b"%PDF-1.4 test"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == (
        'attachment; filename="DC-2627-102.pdf"'
    )
    get_invoice_pdf.assert_awaited_once_with(
        organization_id=42, payment_order_id=200, created_by="provider-123"
    )


@pytest.mark.parametrize(("mps_status", "status"), [(404, 404), (500, 502)])
def test_invoice_pdf_maps_mps_errors(monkeypatch, mps_status, status):
    request = httpx.Request("GET", "http://mps/invoices/200/pdf")
    error = httpx.HTTPStatusError(
        "mps", request=request, response=httpx.Response(mps_status, request=request)
    )
    get_invoice_pdf = AsyncMock(side_effect=error)
    with _billing_client(monkeypatch, get_invoice_pdf=get_invoice_pdf) as client:
        response = client.get("/organizations/billing/invoices/200/pdf")

    assert response.status_code == status


@pytest.mark.parametrize(
    "path",
    ["/organizations/billing/payments", "/organizations/billing/invoices/200/pdf"],
)
def test_invoice_routes_are_404_in_oss_even_without_an_organization(monkeypatch, path):
    with _billing_client(monkeypatch, mode="oss", organization_id=None) as client:
        response = client.get(path)

    assert response.status_code == 404


@pytest.mark.parametrize(
    "path",
    ["/organizations/billing/payments", "/organizations/billing/invoices/200/pdf"],
)
def test_invoice_routes_keep_the_clients_own_http_errors(monkeypatch, path):
    error = HTTPException(
        status_code=400, detail="Hosted billing requires a Stack team"
    )
    with _billing_client(
        monkeypatch,
        list_payments=AsyncMock(side_effect=error),
        get_invoice_pdf=AsyncMock(side_effect=error),
    ) as client:
        response = client.get(path)

    assert response.status_code == 400
    assert response.json()["detail"] == "Hosted billing requires a Stack team"


def test_billing_payments_reports_a_malformed_mps_payload_as_502(monkeypatch):
    malformed = {"payments": [{"payment_order_id": 200, "paid_at": None}]}
    with _billing_client(
        monkeypatch, list_payments=AsyncMock(return_value=malformed)
    ) as client:
        response = client.get("/organizations/billing/payments")

    assert response.status_code == 502


LLM_RATES = [
    {
        "model": "example/test",
        "input_usd": "1.23",
        "cached_usd": "0.45",
        "output_usd": "3.21",
        "changed_at": "2026-06-12T00:00:00Z",
    }
]


def test_grouped_ledger_keeps_filtered_and_lifetime_totals_separate(monkeypatch):
    details = [
        {
            "model": "example/test",
            "input_tokens": 1000,
            "cached_tokens": 300,
            "output_tokens": 200,
            "credits": 1.23,
        }
    ]
    ledger = {
        "account": {"id": 7, "billing_mode": "v2", "cached_balance_credits": 250},
        "ledger_entries": [
            {
                "id": 99,
                "entry_type": "debit",
                "origin": "llm_usage",
                "credits_delta": "-1.23",
                "balance_after": 250,
                "created_at": "2026-06-12T00:00:00Z",
                "llm_details": [dict(details[0], credits="1.2300")],
            }
        ],
        "total_debits_credits": "75",
        "filtered_debits_credits": "1.2300",
    }
    with _billing_client(
        monkeypatch, get_credit_ledger=AsyncMock(return_value=ledger)
    ) as client:
        response = client.get("/organizations/billing/credits")
    assert response.status_code == 200
    data = response.json()
    assert data["total_credits_used"] == 75
    assert data["filtered_debits_credits"] == 1.23
    assert data["ledger_entries"][0]["llm_details"] == details


def test_billing_rates_pass_on_what_mps_charges(monkeypatch):
    pricing = AsyncMock(
        return_value={
            "account_id": "acct_1",
            "stack_team_id": "team",
            "llm_rates": LLM_RATES,
            "platform_usage": {
                "metric_code": "platform_usage",
                "display_name": "Platform usage",
                "unit": "minute",
                "price_per_minute": "0.01",
                "currency": "USD",
                "rounding_policy": "ceil_minute",
            },
            # A negotiated rate arrives the same way as the standard one.
            "dograh_model": {
                "metric_code": "voice_minutes",
                "display_name": "Dograh model usage",
                "unit": "minute",
                "price_per_minute": "0.045",
                "currency": "USD",
                "rounding_policy": "ceil_1_second",
            },
        }
    )
    with _billing_client(monkeypatch, get_billing_pricing=pricing) as client:
        response = client.get("/organizations/billing/rates")

    assert response.status_code == 200
    assert response.json() == {
        "llm_rates": LLM_RATES,
        "platform_fee": {
            "display_name": "Platform usage",
            "price_per_minute": 0.01,
            "currency": "USD",
            "rounding_policy": "ceil_minute",
        },
        "dograh_models": {
            "display_name": "Dograh model usage",
            "price_per_minute": 0.045,
            "currency": "USD",
            "rounding_policy": "ceil_1_second",
        },
    }
    pricing.assert_awaited_once_with(42)


def test_billing_rates_leave_out_a_metric_mps_cannot_price(monkeypatch):
    pricing = AsyncMock(return_value={"platform_usage": None, "dograh_model": None})
    with _billing_client(monkeypatch, get_billing_pricing=pricing) as client:
        response = client.get("/organizations/billing/rates")

    assert response.status_code == 200
    assert response.json() == {
        "platform_fee": None,
        "dograh_models": None,
        "llm_rates": [],
    }


def test_oss_rates_price_the_connected_account_without_a_platform_fee(monkeypatch):
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "find_connected_account",
        AsyncMock(
            return_value={"service_key": "mps_sk_connected", "team_name": "Acme"}
        ),
    )
    key_pricing = AsyncMock(
        return_value={
            "llm_rates": LLM_RATES,
            "platform_usage": {
                "display_name": "Platform usage",
                "price_per_minute": "0.01",
                "currency": "USD",
                "rounding_policy": "ceil_minute",
            },
            "dograh_model": {
                "display_name": "Dograh model usage",
                "price_per_minute": "0.04",
                "currency": "USD",
                "rounding_policy": "ceil_1_second",
            },
        }
    )
    hosted_pricing = AsyncMock()
    with _billing_client(
        monkeypatch,
        mode="oss",
        get_service_key_pricing=key_pricing,
        get_billing_pricing=hosted_pricing,
    ) as client:
        response = client.get("/organizations/billing/rates")

    assert response.status_code == 200
    assert response.json() == {
        "llm_rates": LLM_RATES,
        "platform_fee": None,
        "dograh_models": {
            "display_name": "Dograh model usage",
            "price_per_minute": 0.04,
            "currency": "USD",
            "rounding_policy": "ceil_1_second",
        },
    }
    key_pricing.assert_awaited_once_with("mps_sk_connected", organization_id=42)
    hosted_pricing.assert_not_awaited()


@pytest.mark.parametrize(
    ("connected", "key_pricing"),
    [
        # Never connected: there is no account to price.
        (None, AsyncMock()),
        # MPS will not price the key, e.g. one with no account behind it.
        ({"service_key": "mps_sk_old"}, AsyncMock(return_value=None)),
    ],
)
def test_oss_rates_are_empty_without_a_priced_account(
    monkeypatch, connected, key_pricing
):
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "find_connected_account",
        AsyncMock(return_value=connected),
    )
    with _billing_client(
        monkeypatch, mode="oss", get_service_key_pricing=key_pricing
    ) as client:
        response = client.get("/organizations/billing/rates")

    assert response.status_code == 200
    assert response.json() == {
        "platform_fee": None,
        "dograh_models": None,
        "llm_rates": [],
    }


@pytest.mark.asyncio
async def test_billing_links_managed_calls_and_legacy_charges(monkeypatch):
    monkeypatch.setattr(organization_usage, "DEPLOYMENT_MODE", "saas")
    common = dict(
        entry_type="debit",
        credits_delta=-1,
        balance_after=10,
        created_at="2026-06-12T00:00:00Z",
        origin="carrier_call",
    )
    entries = [
        dict(common, id=1, workflow_run_id=123),
        dict(common, id=2, metadata={"provider": "plivo", "call_id": "legacy"}),
        dict(common, id=3, metadata={"provider": "plivo", "call_id": "ambiguous"}),
        dict(common, id=4, workflow_run_id=456, origin="platform_usage"),
        dict(common, id=5, workflow_run_id=789),
    ]
    monkeypatch.setattr(
        organization_usage.mps_service_key_client,
        "get_credit_ledger",
        AsyncMock(
            return_value={
                "account": {"id": 1, "billing_mode": "credits"},
                "ledger_entries": entries,
            }
        ),
    )
    lookup = AsyncMock(
        return_value=[
            (123, 7, None),
            (321, 8, "legacy"),
            (111, 9, "ambiguous"),
            (222, 9, "ambiguous"),
            (456, 10, None),
        ]
    )
    monkeypatch.setattr(organization_usage.db_client, "get_billing_run_links", lookup)
    result = await organization_usage.get_billing_credits(
        page=1,
        limit=50,
        user=SimpleNamespace(provider_id="user", selected_organization_id=42),
    )
    lookup.assert_awaited_once_with(42, {123, 456, 789}, {"legacy", "ambiguous"})
    assert [
        (entry.workflow_run_id, entry.workflow_id) for entry in result.ledger_entries
    ] == [(123, 7), (321, 8), (None, None), (456, 10), (789, None)]


@pytest.mark.asyncio
async def test_billing_links_query_scopes_run_and_carrier_matches(
    db_session, async_session
):
    from uuid import uuid4

    from api.db.models import OrganizationModel, WorkflowModel, WorkflowRunModel

    orgs = [OrganizationModel(provider_id=str(uuid4())) for _ in range(2)]
    async_session.add_all(orgs)
    await async_session.flush()
    local, other = [WorkflowModel(organization_id=o.id, name="Billing") for o in orgs]
    async_session.add_all([local, other])
    await async_session.flush()

    def make_run(workflow, mode):
        return WorkflowRunModel(
            name="Billing",
            workflow_id=workflow.id,
            mode=mode,
            gathered_context={"call_id": "same-call"},
        )

    first, second, unrelated, explicit, foreign = [
        make_run(local, "plivo"),
        make_run(local, "plivo"),
        make_run(local, "twilio"),
        make_run(local, "telnyx"),
        make_run(other, "plivo"),
    ]
    async_session.add_all([first, second, unrelated, explicit, foreign])
    await async_session.flush()
    links = await db_session.get_billing_run_links(
        orgs[0].id, {first.id, explicit.id, foreign.id}, {"same-call"}
    )
    assert sorted(links) == sorted(
        [
            (first.id, local.id, "same-call"),
            (second.id, local.id, "same-call"),
            (explicit.id, local.id, None),
        ]
    )
