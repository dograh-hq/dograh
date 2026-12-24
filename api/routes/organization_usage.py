import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from api.constants import DEPLOYMENT_MODE, UI_APP_URL
from api.db import db_client
from api.db.models import UserModel
from api.services.authz.context import AuthContext, get_auth_context, require
from api.services.authz.permissions import Perm
from api.services.authz.redaction import redact_runs
from api.services.call_concurrency import call_concurrency
from api.services.content_access import record_access, record_runs
from api.services.mps_service_key_client import mps_service_key_client
from api.services.reports import generate_usage_runs_report_csv
from api.utils.artifacts import artifact_url
from api.utils.recording_artifacts import has_recording_track

router = APIRouter(prefix="/organizations")


class OrganizationConcurrentCallsResponse(BaseModel):
    organization_id: int
    active_calls: int = Field(
        ge=0,
        description=(
            "Occupied concurrent call slots across all workers, including "
            "dialing/ringing reservations. Excludes expired slots."
        ),
    )


@router.get(
    "/concurrent-calls",
    response_model=OrganizationConcurrentCallsResponse,
    responses={
        401: {"description": "Missing or invalid credentials"},
        503: {"description": "The current call count is unavailable"},
    },
)
async def get_organization_concurrent_calls(
    response: Response,
    user: Annotated[UserModel, Depends(require(Perm.CALLS_READ))],
) -> OrganizationConcurrentCallsResponse:
    """Get your organization's current concurrent call count across all workers.

    Authenticate with X-API-Key; the key determines the organization. Session
    authentication also works for the user's selected organization. Counts
    occupied call slots, including dialing/ringing calls before media starts,
    using the concurrency limiter's stale-slot expiry. This is a snapshot,
    not a reservation of capacity for a future call.
    """
    organization_id = user.selected_organization_id
    try:
        async with asyncio.timeout(5):
            active_calls = await call_concurrency.get_org_active_calls(organization_id)
    except (RedisError, OSError):
        logger.exception(
            "Organization call count unavailable for org {}", organization_id
        )
        raise HTTPException(
            status_code=503,
            detail="Concurrent call count unavailable",
            headers={"Cache-Control": "no-store"},
        ) from None

    response.headers["Cache-Control"] = "no-store"
    return OrganizationConcurrentCallsResponse(
        organization_id=organization_id, active_calls=active_calls
    )


class CurrentUsageResponse(BaseModel):
    period_start: str
    period_end: str
    used_dograh_tokens: float
    total_duration_seconds: int
    used_amount_usd: Optional[float] = None
    currency: Optional[str] = None
    price_per_second_usd: Optional[float] = None


class MPSCreditPurchaseUrlResponse(BaseModel):
    checkout_url: str


class MPSBillingAccountResponse(BaseModel):
    id: int
    organization_id: int
    billing_mode: str
    cached_balance_credits: float
    currency: str


class LLMUsageDetail(BaseModel):
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int = 0
    credits: float


class MPSCreditLedgerEntryResponse(BaseModel):
    llm_details: list[LLMUsageDetail] | None = None
    id: int
    entry_type: str
    origin: Optional[str] = None
    credits_delta: float
    balance_after: float
    amount_minor: Optional[int] = None
    amount_currency: Optional[str] = None
    payment_order_id: Optional[int] = None
    metric_code: Optional[str] = None
    correlation_id: Optional[str] = None
    aggregation_key: Optional[str] = None
    usage_event_id: Optional[int] = None
    workflow_run_id: Optional[int] = None
    workflow_id: Optional[int] = None
    billable_quantity: Optional[float] = None
    quantity_unit: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: str


class MPSBillingCreditsResponse(BaseModel):
    filtered_debits_credits: float | None = None
    total_credits_used: float = 0.0
    remaining_credits: float = 0.0
    total_quota: float = 0.0
    account: Optional[MPSBillingAccountResponse] = None
    ledger_entries: List[MPSCreditLedgerEntryResponse] = Field(default_factory=list)
    total_count: int = 0
    page: int = 1
    limit: int = 50
    total_pages: int = 0
    # Self-hosted: whether the balance is that of a connected Dograh account
    # (and its team name), as opposed to a key pasted into a provider.
    connected_account: bool = False
    connected_account_name: Optional[str] = None


def _optional_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class WorkflowRunUsageResponse(BaseModel):
    id: int
    workflow_id: int
    workflow_name: Optional[str]
    name: str
    created_at: str
    dograh_token_usage: float
    call_duration_seconds: int
    recording_url: Optional[str] = None
    transcript_url: Optional[str] = None
    user_recording_url: Optional[str] = None
    bot_recording_url: Optional[str] = None
    recording_public_url: Optional[str] = None
    transcript_public_url: Optional[str] = None
    user_recording_public_url: Optional[str] = None
    bot_recording_public_url: Optional[str] = None
    public_access_token: Optional[str] = None
    phone_number: Optional[str] = Field(
        default=None,
        deprecated=True,
        description="Deprecated. Use caller_number and called_number instead.",
    )
    caller_number: Optional[str] = None
    called_number: Optional[str] = None
    call_type: Optional[str] = None
    mode: Optional[str] = None
    disposition: Optional[str] = None
    initial_context: Optional[Dict[str, Any]] = None
    gathered_context: Optional[Dict[str, Any]] = None
    # New USD field
    charge_usd: Optional[float] = None


class UsageHistoryResponse(BaseModel):
    runs: List[WorkflowRunUsageResponse]
    total_dograh_tokens: float
    total_duration_seconds: int
    total_count: int
    page: int
    limit: int
    total_pages: int


class DailyUsageItem(BaseModel):
    date: str
    minutes: float
    cost_usd: Optional[float] = None
    dograh_tokens: float
    call_count: int


class DailyUsageBreakdownResponse(BaseModel):
    breakdown: List[DailyUsageItem]
    total_minutes: float
    total_cost_usd: Optional[float] = None
    total_dograh_tokens: float
    currency: Optional[str] = None


@router.get("/usage/current-period", response_model=CurrentUsageResponse)
async def get_current_period_usage(user: UserModel = Depends(require(Perm.CALLS_READ))):
    """Get current reporting-period usage for the user's organization."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    try:
        usage = await db_client.get_current_usage(user.selected_organization_id)
        return usage
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def _oss_mps_credits_response(user: UserModel) -> MPSBillingCreditsResponse:
    """Read the balance of the Dograh account this workspace connected.

    Calls are charged to whichever key their model configuration holds; this
    is the connected account's balance, whatever keys were added since. A
    workspace that never connected shows the key its Dograh features run on.
    """
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    account = await mps_service_key_client.find_connected_account(
        user.selected_organization_id
    )
    service_key = (
        account["service_key"]
        if account
        else await mps_service_key_client.find_runtime_service_key(
            user.selected_organization_id
        )
    )
    if not service_key:
        # Fresh OSS installs have no models until they connect an account/BYOK.
        return MPSBillingCreditsResponse()
    try:
        usage = await mps_service_key_client.check_service_key_usage(service_key)
    except httpx.HTTPStatusError as exc:
        # A key that was pasted and has since been rejected is not a connected
        # account: answer "not connected" so the page asks to reconnect. Every
        # other failure stays an error.
        if account is None and exc.response.status_code in (401, 403):
            return MPSBillingCreditsResponse()
        raise

    total_used = float(usage.get("total_credits_used", 0.0))
    total_remaining = float(usage.get("remaining_credits", 0.0))
    return MPSBillingCreditsResponse(
        total_credits_used=total_used,
        remaining_credits=total_remaining,
        total_quota=total_used + total_remaining,
        connected_account_name=(account or {}).get("team_name"),
        connected_account=account is not None,
    )


@router.get("/billing/credits", response_model=MPSBillingCreditsResponse)
async def get_billing_credits(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    user: UserModel = Depends(require(Perm.BILLING_READ)),
    entry_type: Annotated[
        Literal["credit", "purchase", "debit", "grant", "additional_credit"] | None,
        Query(
            description="Entry type; credit includes purchases, grants, and additional credits"
        ),
    ] = None,
    start_date: Annotated[
        date | None, Query(description="Inclusive calendar date in timezone")
    ] = None,
    end_date: Annotated[
        date | None, Query(description="Inclusive calendar date in timezone")
    ] = None,
    timezone: Annotated[
        str, Query(description="IANA timezone for the selected calendar dates")
    ] = "UTC",
):
    """Return per-key MPS credits (OSS) or the org's paginated billing ledger."""
    try:
        if DEPLOYMENT_MODE == "oss":
            return await _oss_mps_credits_response(user)

        if not user.selected_organization_id:
            raise HTTPException(status_code=400, detail="No organization selected")

        if start_date is not None and end_date is not None and start_date > end_date:
            raise HTTPException(
                status_code=422, detail="start_date must not follow end_date"
            )
        try:
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            # Some browsers report deprecated IANA aliases (e.g. "Asia/Calcutta")
            # or otherwise unresolvable names. Degrade to UTC instead of failing
            # the whole billing page.
            logger.warning(
                f"Unresolvable billing timezone {timezone!r}; falling back to UTC"
            )
            zone = UTC
        try:
            start_at = (
                datetime.combine(start_date, time.min, zone).astimezone(UTC)
                if start_date is not None
                else None
            )
            end_at = (
                datetime.combine(
                    end_date + timedelta(days=1), time.min, zone
                ).astimezone(UTC)
                if end_date is not None
                else None
            )
        except (ValueError, OverflowError):
            raise HTTPException(
                status_code=422, detail="Invalid billing date range"
            ) from None

        organization_id = user.selected_organization_id
        ledger = await mps_service_key_client.get_credit_ledger(
            organization_id=organization_id,
            page=page,
            limit=limit,
            created_by=str(user.provider_id),
            entry_type=entry_type,
            start_date=start_at,
            end_date=end_at,
        )
        account = ledger.get("account") or {}
        ledger_entries = ledger.get("ledger_entries") or []
        total_count = int(ledger.get("total_count") or len(ledger_entries))
        response_limit = int(ledger.get("limit") or limit)
        total_pages = int(
            ledger.get("total_pages")
            or ((total_count + response_limit - 1) // response_limit)
        )
        workflow_ids_by_run_id: dict[int, int] = {}
        workflow_run_ids = {
            workflow_run_id
            for entry in ledger_entries
            if (workflow_run_id := _optional_int(entry.get("workflow_run_id")))
            is not None
        }
        # Older carrier debits only have the Plivo call UUID. Leave the
        # append-only ledger untouched and link only unambiguous local calls.
        legacy_calls = {}
        for entry in ledger_entries:
            if (
                entry.get("origin") != "carrier_call"
                or entry.get("workflow_run_id") is not None
            ):
                continue
            metadata = entry.get("metadata") or {}
            if metadata.get("provider") == "plivo" and metadata.get("call_id"):
                legacy_calls[entry["id"]] = metadata["call_id"]
        if workflow_run_ids or legacy_calls:
            links = await db_client.get_billing_run_links(
                organization_id, workflow_run_ids, set(legacy_calls.values())
            )
            runs_by_call: dict[str, int | None] = {}
            for run_id, workflow_id, call_id in links:
                workflow_ids_by_run_id[run_id] = workflow_id
                if call_id:
                    runs_by_call[call_id] = None if call_id in runs_by_call else run_id
            for entry in ledger_entries:
                if entry["id"] in legacy_calls:
                    entry["workflow_run_id"] = runs_by_call.get(
                        legacy_calls[entry["id"]]
                    )

        balance = float(account.get("cached_balance_credits") or 0.0)
        total_debits = sum(
            abs(float(entry.get("credits_delta") or 0.0))
            for entry in ledger_entries
            if float(entry.get("credits_delta") or 0.0) < 0
        )
        if ledger.get("total_debits_credits") is not None:
            total_debits = float(ledger["total_debits_credits"])

        return MPSBillingCreditsResponse(
            total_credits_used=total_debits,
            filtered_debits_credits=ledger.get("filtered_debits_credits"),
            remaining_credits=balance,
            total_quota=balance + total_debits,
            account=MPSBillingAccountResponse(
                id=int(account["id"]),
                organization_id=organization_id,
                billing_mode=str(account["billing_mode"]),
                cached_balance_credits=balance,
                currency=str(account.get("currency") or "USD"),
            ),
            ledger_entries=[
                MPSCreditLedgerEntryResponse(
                    id=int(entry["id"]),
                    entry_type=str(entry["entry_type"]),
                    origin=entry.get("origin"),
                    credits_delta=float(entry.get("credits_delta") or 0.0),
                    balance_after=float(entry.get("balance_after") or 0.0),
                    amount_minor=entry.get("amount_minor"),
                    amount_currency=entry.get("amount_currency"),
                    payment_order_id=entry.get("payment_order_id"),
                    metric_code=entry.get("metric_code"),
                    correlation_id=entry.get("correlation_id"),
                    aggregation_key=entry.get("aggregation_key"),
                    usage_event_id=_optional_int(entry.get("usage_event_id")),
                    workflow_run_id=_optional_int(entry.get("workflow_run_id")),
                    workflow_id=(
                        workflow_ids_by_run_id.get(
                            _optional_int(entry.get("workflow_run_id"))
                        )
                        if entry.get("workflow_run_id") is not None
                        else None
                    ),
                    billable_quantity=(
                        float(entry["billable_quantity"])
                        if entry.get("billable_quantity") is not None
                        else None
                    ),
                    quantity_unit=entry.get("quantity_unit"),
                    metadata=entry.get("metadata") or {},
                    llm_details=entry.get("llm_details"),
                    created_at=str(entry["created_at"]),
                )
                for entry in ledger_entries
            ],
            total_count=total_count,
            page=int(ledger.get("page") or page),
            limit=response_limit,
            total_pages=total_pages,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Failed to fetch billing credits: {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


@router.post(
    "/usage/mps-credits/purchase-url",
    response_model=MPSCreditPurchaseUrlResponse,
)
async def create_mps_credit_purchase_url(
    user: UserModel = Depends(require(Perm.BILLING_READ)),
):
    """Create a checkout URL for purchasing organization credits."""
    organization_id = user.selected_organization_id
    assert organization_id is not None

    try:
        if DEPLOYMENT_MODE == "oss":
            session = await mps_service_key_client.create_service_key_purchase_url(
                organization_id
            )
        else:
            session = await mps_service_key_client.create_credit_purchase_url(
                organization_id=organization_id,
                created_by=str(user.provider_id),
                return_url=f"{UI_APP_URL.rstrip('/')}/billing",
                billing_details={
                    "source": "dograh_billing",
                    "dograh_user_id": str(user.id),
                    "dograh_provider_id": str(user.provider_id),
                },
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Failed to create MPS credit purchase URL: {exc}")
        raise HTTPException(
            status_code=502,
            detail="Failed to create credit purchase URL",
        )

    checkout_url = session.get("checkout_url")
    if not checkout_url:
        logger.error(f"MPS checkout session response missing checkout_url: {session}")
        raise HTTPException(
            status_code=502,
            detail="MPS checkout session response missing checkout_url",
        )
    return MPSCreditPurchaseUrlResponse(checkout_url=checkout_url)


class BillingPaymentResponse(BaseModel):
    payment_order_id: int
    paid_at: str
    amount_minor: int
    currency: str
    gateway_payment_id: Optional[str] = None
    invoice_number: Optional[str] = None
    invoice_status: Literal["issued", "pending", "unavailable"]


class BillingPaymentsResponse(BaseModel):
    payments: List[BillingPaymentResponse]


def _require_hosted_billing() -> None:
    """Payments and invoices exist only on hosted deployments.

    A route-level dependency so that it answers before the permission check:
    on a self-hosted install these routes are simply absent, whoever asks.
    """
    if DEPLOYMENT_MODE == "oss":
        raise HTTPException(
            status_code=404, detail="Billing is not available in OSS mode"
        )


@router.get(
    "/billing/payments",
    response_model=BillingPaymentsResponse,
    dependencies=[Depends(_require_hosted_billing)],
)
async def get_billing_payments(user: UserModel = Depends(require(Perm.BILLING_READ))):
    """Paid credit top-ups, newest first, each with its tax invoice if any."""
    organization_id = user.selected_organization_id
    if not organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    try:
        result = await mps_service_key_client.list_payments(
            organization_id=organization_id, created_by=str(user.provider_id)
        )
        return BillingPaymentsResponse(**result)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Failed to list payments for org {organization_id}: {exc}")
        raise HTTPException(status_code=502, detail="Could not load payments")


class BillingRateResponse(BaseModel):
    """One per-minute rate, as MPS charges it to this workspace."""

    display_name: str
    price_per_minute: float
    currency: str
    rounding_policy: str


class LLMRateResponse(BaseModel):
    """Workspace rates per million tokens, supplied by MPS."""

    model: str
    input_usd: str
    cached_usd: str
    output_usd: str
    changed_at: datetime


class BillingRatesResponse(BaseModel):
    llm_rates: list[LLMRateResponse] = Field(default_factory=list)
    # Charged on every voice call, whichever models it uses.
    platform_fee: BillingRateResponse | None = None
    # Charged on top for calls that use Dograh-hosted models.
    dograh_models: BillingRateResponse | None = None


def _billing_rate(price: dict | None) -> BillingRateResponse | None:
    if not price:
        return None
    return BillingRateResponse(
        display_name=str(price.get("display_name") or ""),
        price_per_minute=float(price["price_per_minute"]),
        currency=str(price.get("currency") or "USD"),
        rounding_policy=str(price.get("rounding_policy") or ""),
    )


@router.get("/billing/rates", response_model=BillingRatesResponse)
async def get_billing_rates(user: UserModel = Depends(require(Perm.BILLING_READ))):
    """The voice and token rates this workspace pays, including negotiated rates.

    MPS owns pricing; this only passes on what it reports. Self-hosted
    workspaces get the rate of the Dograh account they connected.
    """
    organization_id = user.selected_organization_id
    if not organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    if DEPLOYMENT_MODE == "oss":
        account = await mps_service_key_client.find_connected_account(organization_id)
        if not account:
            return BillingRatesResponse()
        pricing = await mps_service_key_client.get_service_key_pricing(
            account["service_key"], organization_id=organization_id
        )
        if not pricing:
            return BillingRatesResponse()
        # Self-hosted calls pay no platform fee: only hosted Dograh reports it.
        return BillingRatesResponse(
            dograh_models=_billing_rate(pricing.get("dograh_model")),
            llm_rates=pricing.get("llm_rates") or [],
        )
    # MPSUnavailableError is logged at the client and becomes a 503.
    pricing = await mps_service_key_client.get_billing_pricing(organization_id)
    return BillingRatesResponse(
        llm_rates=pricing.get("llm_rates") or [],
        platform_fee=_billing_rate(pricing.get("platform_usage")),
        dograh_models=_billing_rate(pricing.get("dograh_model")),
    )


@router.get(
    "/billing/invoices/{payment_order_id}/pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
    dependencies=[Depends(_require_hosted_billing)],
)
async def download_billing_invoice(
    payment_order_id: int, user: UserModel = Depends(require(Perm.BILLING_READ))
):
    """Download a paid credit top-up's tax invoice as a PDF."""
    organization_id = user.selected_organization_id
    if not organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    try:
        mps_response = await mps_service_key_client.get_invoice_pdf(
            organization_id=organization_id,
            payment_order_id=payment_order_id,
            created_by=str(user.provider_id),
        )
    except HTTPException:
        raise
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=404, detail="Invoice not found")
        logger.error(f"Failed to fetch invoice for order {payment_order_id}: {exc}")
        raise HTTPException(status_code=502, detail="Could not download invoice")
    except Exception as exc:
        logger.error(f"Failed to fetch invoice for order {payment_order_id}: {exc}")
        raise HTTPException(status_code=502, detail="Could not download invoice")
    return Response(
        content=mps_response.content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": mps_response.headers.get(
                "content-disposition", 'attachment; filename="invoice.pdf"'
            )
        },
    )


FILTERS_DESCRIPTION = """\
JSON-encoded array of filter objects. Each object has the shape:

```json
{ "attribute": "<name>", "type": "<type>", "value": <value> }
```

Supported `attribute` / `type` / `value` combinations:

| attribute       | type          | value shape                                  | matches                                              |
|-----------------|---------------|----------------------------------------------|------------------------------------------------------|
| `runId`         | `number`      | `{ "value": 12345 }`                         | exact run id                                         |
| `workflowId`    | `number`      | `{ "value": 42 }`                            | exact agent (workflow) id                            |
| `campaignId`    | `number`      | `{ "value": 7 }`                             | exact campaign id                                    |
| `callerNumber`  | `text`        | `{ "value": "415555" }`                      | substring match on `initial_context.caller_number`   |
| `calledNumber`  | `text`        | `{ "value": "9911848" }`                     | substring match on `initial_context.called_number`   |
| `dispositionCode` | `multiSelect` | `{ "codes": ["XFER", "DNC"] }`             | any of the codes in `gathered_context.mapped_call_disposition` |
| `duration`      | `numberRange` | `{ "min": 60, "max": 300 }`                  | call duration (seconds), inclusive bounds            |
| `callDirection` | `radio`       | `{ "status": "inbound" }`                    | `inbound` or `outbound`; any other value matches all |
| `callChannel`   | `radio`       | `{ "status": "telephony" }`                  | `telephony`, `web`, or `chat` — the group of run modes for that channel |

Unknown attributes and unsupported `type` values are silently ignored.

Date filtering on this endpoint is done via the dedicated `start_date` / `end_date` query params, not via a `dateRange` filter object.
"""


@router.get("/usage/runs", response_model=UsageHistoryResponse)
async def get_usage_history(
    start_date: Optional[str] = Query(
        None,
        description="ISO 8601 date-time string (UTC). Lower bound (inclusive) on `created_at`.",
        examples=["2026-04-01T00:00:00Z"],
    ),
    end_date: Optional[str] = Query(
        None,
        description="ISO 8601 date-time string (UTC). Upper bound (inclusive) on `created_at`.",
        examples=["2026-05-01T00:00:00Z"],
    ),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    filters: Optional[str] = Query(
        None,
        description=FILTERS_DESCRIPTION,
        examples=[
            '[{"attribute":"callerNumber","type":"text","value":{"value":"415555"}}]',
            '[{"attribute":"campaignId","type":"number","value":{"value":7}},'
            '{"attribute":"duration","type":"numberRange","value":{"min":60,"max":300}}]',
            '[{"attribute":"dispositionCode","type":"multiSelect","value":{"codes":["XFER","DNC"]}}]',
        ],
    ),
    sort_by: Optional[str] = Query(
        None,
        description="Field to sort by ('duration'). Defaults to `created_at`.",
        examples=["duration"],
    ),
    sort_order: str = Query(
        "desc",
        description="Sort order ('asc' or 'desc').",
        pattern="^(asc|desc)$",
    ),
    user: UserModel = Depends(require(Perm.CALLS_READ)),
    context: AuthContext = Depends(get_auth_context),
):
    """Get paginated workflow runs with usage for the organization."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    # Parse dates if provided
    start_dt = datetime.fromisoformat(start_date) if start_date else None
    end_dt = datetime.fromisoformat(end_date) if end_date else None

    # Parse filters if provided
    parsed_filters = None
    if filters:
        try:
            parsed_filters = json.loads(filters)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid filters format")

    try:
        offset = (page - 1) * limit
        (
            runs,
            total_count,
            total_tokens,
            total_duration,
        ) = await db_client.get_usage_history(
            user.selected_organization_id,
            start_date=start_dt,
            end_date=end_dt,
            limit=limit,
            offset=offset,
            filters=parsed_filters,
            sort_by=sort_by,
            sort_order=sort_order,
        )

        total_pages = (total_count + limit - 1) // limit

        for run in runs:
            public_access_token = run.get("public_access_token")
            run["transcript_public_url"] = artifact_url(
                public_access_token, "transcript"
            )
            run["recording_public_url"] = artifact_url(public_access_token, "recording")
            run["user_recording_public_url"] = (
                artifact_url(public_access_token, "user_recording")
                if has_recording_track(run.get("extra"), "user")
                else None
            )
            run["bot_recording_public_url"] = (
                artifact_url(public_access_token, "bot_recording")
                if has_recording_track(run.get("extra"), "bot")
                else None
            )
            run.pop("extra", None)

        await record_runs(user, context, runs)
        runs = await redact_runs(runs, context)

        return {
            "runs": runs,
            "total_dograh_tokens": total_tokens,
            "total_duration_seconds": total_duration,
            "total_count": total_count,
            "page": page,
            "limit": limit,
            "total_pages": total_pages,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/usage/runs/report")
async def download_usage_runs_report(
    start_date: Optional[str] = Query(
        None,
        description="ISO 8601 date-time string (UTC). Lower bound (inclusive) on `created_at`.",
    ),
    end_date: Optional[str] = Query(
        None,
        description="ISO 8601 date-time string (UTC). Upper bound (inclusive) on `created_at`.",
    ),
    filters: Optional[str] = Query(
        None,
        description=FILTERS_DESCRIPTION,
    ),
    user: UserModel = Depends(require(Perm.CALLS_CONTENT_READ)),
) -> StreamingResponse:
    """Download a CSV of runs matching the same filters as `/usage/runs`."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    start_dt = datetime.fromisoformat(start_date) if start_date else None
    end_dt = datetime.fromisoformat(end_date) if end_date else None

    parsed_filters = None
    if filters:
        try:
            parsed_filters = json.loads(filters)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid filters format")

    await record_access(
        user, "organization", [user.selected_organization_id], action="export"
    )
    output, filename = await generate_usage_runs_report_csv(
        user.selected_organization_id,
        start_date=start_dt,
        end_date=end_dt,
        filters=parsed_filters,
    )

    return StreamingResponse(
        output,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/usage/daily-breakdown", response_model=DailyUsageBreakdownResponse)
async def get_daily_usage_breakdown(
    days: int = Query(7, ge=1, le=30, description="Number of days to include"),
    user: UserModel = Depends(require(Perm.CALLS_READ)),
):
    """Get daily usage breakdown for the last N days. Only available for organizations with pricing."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    try:
        # Get organization to check if it has pricing
        org = await db_client.get_organization_by_id(user.selected_organization_id)
        if not org or org.price_per_second_usd is None:
            raise HTTPException(
                status_code=400,
                detail="Daily breakdown is only available for organizations with pricing configured",
            )

        # Calculate date range
        end_date = datetime.now()
        start_date = end_date - timedelta(days=days - 1)
        start_date = start_date.replace(hour=0, minute=0, second=0, microsecond=0)

        # Get daily breakdown
        breakdown = await db_client.get_daily_usage_breakdown(
            user.selected_organization_id,
            start_date,
            end_date,
            org.price_per_second_usd,
        )

        return breakdown
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
