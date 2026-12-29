import json
from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator

from api.constants import (
    DEFAULT_CAMPAIGN_RETRY_CONFIG,
    DEFAULT_ORG_CONCURRENCY_LIMIT,
)
from api.db import db_client
from api.db.models import UserModel
from api.enums import OrganizationConfigurationKey
from api.schemas.campaign import (
    CampaignTrafficStatsResponse,
    TrafficSplitRequest,
    TrafficSplitResponse,
)
from api.services.authz.context import AuthContext, get_auth_context, require
from api.services.authz.permissions import Perm
from api.services.authz.redaction import redact_runs
from api.services.campaign.runner import campaign_runner_service
from api.services.campaign.source_sync import CampaignSourceSyncService
from api.services.campaign.source_sync_factory import get_sync_service
from api.services.campaign.traffic_split import (
    build_split,
    campaign_split,
    primary_workflow_id,
    resolve_variants,
    split_response,
    traffic_stats,
    validate_variant_templates,
)
from api.services.content_access import record_access, record_runs
from api.services.filesystem.errors import storage_error_details
from api.services.quota_service import authorize_workflow_run_start
from api.services.reports import generate_campaign_report_csv
from api.services.storage import storage_fs
from api.services.telephony.outbound_readiness import (
    OutboundConfigurationNotFoundError,
    OutboundSetupIncompleteError,
    requires_e164_destinations,
    resolve_outbound_configuration_id,
)
from api.utils.storage_keys import (
    CAMPAIGNS_PREFIX,
    download_expiration,
    is_organization_storage_key,
)

router = APIRouter(prefix="/campaign")


async def _get_org_concurrent_limit(organization_id: int) -> int:
    """Get the concurrent call limit for an organization."""
    try:
        config = await db_client.get_configuration(
            organization_id,
            OrganizationConfigurationKey.CONCURRENT_CALL_LIMIT.value,
        )
        if config and config.value:
            return int(config.value.get("value", DEFAULT_ORG_CONCURRENCY_LIMIT))
    except Exception:
        pass
    return DEFAULT_ORG_CONCURRENCY_LIMIT


async def _get_from_numbers_count(
    organization_id: int, telephony_configuration_id: int | None
) -> int:
    """Active caller-ID count for the campaign's selected configuration."""
    if telephony_configuration_id is None:
        return 0
    try:
        cfg = await db_client.get_telephony_configuration_for_org(
            telephony_configuration_id,
            organization_id,
        )
        if cfg:
            addresses = await db_client.list_active_normalized_addresses_for_config(
                cfg.id
            )
            return len(addresses)
    except Exception:
        pass
    return 0


# Caller IDs rotate independently of the concurrency ceiling.
CLI_CONCURRENCY_WARNING = (
    "max_concurrency ({max_concurrency}) is above the {from_numbers_count} caller "
    "ID(s) configured. Caller IDs rotate and may be reused on simultaneous calls."
)


async def _validate_max_concurrency(
    max_concurrency: int,
    organization_id: int,
    telephony_configuration_id: int | None,
) -> list[str]:
    """Check max_concurrency and return any warnings for the operator.

    The organization limit is a hard ceiling and still raises, because it is
    the capacity the platform has agreed to carry. The caller-ID pool is not:
    caller IDs rotate and can be reused by simultaneous calls.

    Raises:
        HTTPException: 400 when the organization limit is exceeded.
    """
    org_limit = await _get_org_concurrent_limit(organization_id)
    if max_concurrency > org_limit:
        raise HTTPException(
            status_code=400,
            detail=(
                f"max_concurrency ({max_concurrency}) cannot exceed organization "
                f"limit ({org_limit})"
            ),
        )

    from_numbers_count = await _get_from_numbers_count(
        organization_id, telephony_configuration_id
    )
    if 0 < from_numbers_count < max_concurrency:
        warning = CLI_CONCURRENCY_WARNING.format(
            max_concurrency=max_concurrency,
            from_numbers_count=from_numbers_count,
        )
        logger.warning(
            f"Campaign concurrency above CLI pool for org {organization_id}, "
            f"config {telephony_configuration_id}: {warning}"
        )
        return [warning]

    return []


async def _validate_dial_rate(rate: int, organization_id: int) -> None:
    org_limit = await _get_org_concurrent_limit(organization_id)
    if rate > org_limit:
        raise HTTPException(
            status_code=400,
            detail=f"rate_limit_per_second ({rate}) cannot exceed organization limit ({org_limit})",
        )


class RetryConfigRequest(BaseModel):
    enabled: bool = True
    max_retries: int = Field(default=2, ge=0, le=10)
    retry_delay_seconds: int = Field(default=120, ge=30, le=3600)
    retry_on_busy: bool = True
    retry_on_no_answer: bool = True
    retry_on_voicemail: bool = True


class RetryConfigResponse(BaseModel):
    enabled: bool
    max_retries: int
    retry_delay_seconds: int
    retry_on_busy: bool
    retry_on_no_answer: bool
    retry_on_voicemail: bool


class TimeSlotRequest(BaseModel):
    day_of_week: int = Field(..., ge=0, le=6)
    start_time: str = Field(..., pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    # An end time of 24:00 covers the last minute of the selected day.
    end_time: str = Field(..., pattern=r"^(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00)$")

    @model_validator(mode="after")
    def validate_times(self):
        if self.start_time >= self.end_time:
            raise ValueError("start_time must be before end_time")
        return self


class ScheduleConfigRequest(BaseModel):
    enabled: bool = True
    timezone: str = "UTC"
    slots: List[TimeSlotRequest] = Field(..., min_length=1, max_length=50)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (KeyError, Exception):
            raise ValueError(f"Invalid timezone: {v}")
        return v


class TimeSlotResponse(BaseModel):
    day_of_week: int
    start_time: str
    end_time: str


class ScheduleConfigResponse(BaseModel):
    enabled: bool
    timezone: str
    slots: List[TimeSlotResponse]


class CircuitBreakerConfigRequest(BaseModel):
    enabled: bool = True
    failure_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    window_seconds: int = Field(default=120, ge=30, le=600)
    min_calls_in_window: int = Field(default=5, ge=1, le=100)


class CircuitBreakerConfigResponse(BaseModel):
    enabled: bool = False
    failure_threshold: float = 0.5
    window_seconds: int = 120
    min_calls_in_window: int = 5


class CreateCampaignRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    workflow_id: int | None = Field(default=None, gt=0)
    traffic_split: TrafficSplitRequest | None = None
    source_type: str = Field(..., pattern="^csv$")
    source_id: str  # CSV file key
    # Optional for backwards compatibility. When omitted, the resolver prefers
    # the marked default and then another ready active configuration.
    telephony_configuration_id: Optional[int] = None
    retry_config: Optional[RetryConfigRequest] = None
    max_concurrency: Optional[int] = Field(default=None, ge=1)
    rate_limit_per_second: int = Field(default=1, ge=1, strict=True)
    schedule_config: Optional[ScheduleConfigRequest] = None
    circuit_breaker: Optional[CircuitBreakerConfigRequest] = None

    @model_validator(mode="after")
    def validate_agent_selection(self):
        if (self.workflow_id is None) == (self.traffic_split is None):
            raise ValueError("Provide exactly one of workflow_id or traffic_split")
        return self


class UpdateCampaignRequest(BaseModel):
    traffic_split: TrafficSplitRequest | None = None
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    retry_config: Optional[RetryConfigRequest] = None
    max_concurrency: Optional[int] = Field(default=None, ge=1)
    rate_limit_per_second: Optional[int] = Field(default=None, ge=1, strict=True)
    schedule_config: Optional[ScheduleConfigRequest] = None
    circuit_breaker: Optional[CircuitBreakerConfigRequest] = None


class CampaignLogEntryResponse(BaseModel):
    """A single timestamped entry from the campaign's append-only log.

    Surfaced in the UI so operators can see why a campaign moved to
    paused / failed without digging through server logs.
    """

    ts: str
    level: str
    event: str
    message: str
    details: Optional[Dict[str, Any]] = None


class CampaignResponse(BaseModel):
    traffic_split: TrafficSplitResponse | None = None
    id: int
    name: str
    workflow_id: int
    workflow_name: str
    state: str
    source_type: str
    source_id: str
    total_rows: Optional[int]
    processed_rows: int
    failed_rows: int
    created_at: datetime
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    retry_config: RetryConfigResponse
    max_concurrency: Optional[int] = None
    rate_limit_per_second: int = 1
    schedule_config: Optional[ScheduleConfigResponse] = None
    circuit_breaker: Optional[CircuitBreakerConfigResponse] = None
    executed_count: int = 0
    total_queued_count: int = 0
    parent_campaign_id: Optional[int] = None
    redialed_campaign_id: Optional[int] = None
    telephony_configuration_id: Optional[int] = None
    telephony_configuration_name: Optional[str] = None
    logs: List[CampaignLogEntryResponse] = Field(default_factory=list)
    # Things the operator should know that are not errors - dialling wider
    # than the caller-ID pool, for instance.
    warnings: List[str] = Field(default_factory=list)


class CampaignsResponse(BaseModel):
    campaigns: List[CampaignResponse]
    total_count: int
    page: int
    limit: int | None
    total_pages: int


class WorkflowRunResponse(BaseModel):
    id: int
    workflow_id: int
    state: str
    created_at: datetime
    completed_at: Optional[datetime]


class CampaignRunsResponse(BaseModel):
    """Paginated response for campaign workflow runs"""

    runs: List[dict]  # WorkflowRunResponseSchema from schemas
    total_count: int
    page: int
    limit: int
    total_pages: int


class CampaignProgressResponse(BaseModel):
    campaign_id: int
    state: str
    total_rows: int
    processed_rows: int
    failed_calls: int
    progress_percentage: float
    source_sync: dict
    rate_limit: int
    started_at: Optional[datetime]
    completed_at: Optional[datetime]


# Default retry config for campaigns


async def _build_campaign_response(
    campaign,
    workflow_name: str,
    executed_count: int = 0,
    total_queued_count: int = 0,
    telephony_configuration_name: Optional[str] = None,
    warnings: Optional[List[str]] = None,
    variant_labels: dict | None = None,
) -> CampaignResponse:
    """Build a CampaignResponse from a campaign model."""
    # Get retry_config from campaign or use defaults
    retry_config = (
        campaign.retry_config
        if campaign.retry_config
        else DEFAULT_CAMPAIGN_RETRY_CONFIG
    )

    # Get max_concurrency, schedule_config, circuit_breaker from orchestrator_metadata
    max_concurrency = None
    schedule_config = None
    circuit_breaker_config = CircuitBreakerConfigResponse()
    parent_campaign_id = None
    redialed_campaign_id = None
    if campaign.orchestrator_metadata:
        max_concurrency = campaign.orchestrator_metadata.get("max_concurrency")
        sc = campaign.orchestrator_metadata.get("schedule_config")
        if sc:
            schedule_config = ScheduleConfigResponse(
                enabled=sc.get("enabled", False),
                timezone=sc.get("timezone", "UTC"),
                slots=[TimeSlotResponse(**slot) for slot in sc.get("slots", [])],
            )
        cb = campaign.orchestrator_metadata.get("circuit_breaker")
        if cb:
            circuit_breaker_config = CircuitBreakerConfigResponse(**cb)
        parent_campaign_id = campaign.orchestrator_metadata.get("parent_campaign_id")
        redialed_campaign_id = campaign.orchestrator_metadata.get(
            "redialed_campaign_id"
        )

    return CampaignResponse(
        traffic_split=await split_response(
            db_client, campaign, workflow_name, variant_labels
        ),
        warnings=warnings or [],
        id=campaign.id,
        name=campaign.name,
        workflow_id=campaign.workflow_id,
        workflow_name=workflow_name,
        state=campaign.state,
        source_type=campaign.source_type,
        source_id=campaign.source_id,
        total_rows=campaign.total_rows,
        processed_rows=campaign.processed_rows,
        failed_rows=campaign.failed_rows,
        created_at=campaign.created_at,
        started_at=campaign.started_at,
        completed_at=campaign.completed_at,
        retry_config=RetryConfigResponse(**retry_config),
        max_concurrency=max_concurrency,
        rate_limit_per_second=campaign.rate_limit_per_second,
        schedule_config=schedule_config,
        circuit_breaker=circuit_breaker_config,
        executed_count=executed_count,
        total_queued_count=total_queued_count,
        parent_campaign_id=parent_campaign_id,
        redialed_campaign_id=redialed_campaign_id,
        telephony_configuration_id=campaign.telephony_configuration_id,
        telephony_configuration_name=telephony_configuration_name,
        logs=[
            CampaignLogEntryResponse(**entry)
            for entry in (campaign.logs or [])
            if isinstance(entry, dict)
        ],
    )


async def _get_campaign_stats(campaign_id: int) -> tuple[int, int]:
    """Return (executed_count, total_queued_count) for a campaign."""
    stats_map = await db_client.get_queued_runs_stats_for_campaigns([campaign_id])
    s = stats_map.get(campaign_id, {})
    return s.get("executed", 0), s.get("total", 0)


async def _get_telephony_configuration_name(
    config_id: Optional[int], organization_id: int
) -> Optional[str]:
    """Resolve the display name for a campaign's telephony configuration.

    Org-scoped lookup so a stale FK from another org (shouldn't happen, but
    cheap to enforce) doesn't leak across tenants.
    """
    if config_id is None:
        return None
    cfg = await db_client.get_telephony_configuration_for_org(
        config_id, organization_id, active_only=False
    )
    return cfg.name if cfg else None


async def _authorize_campaign_variants(campaign, user) -> None:
    if (campaign.orchestrator_metadata or {}).get("traffic_split"):
        try:
            resolved = await resolve_variants(
                db_client,
                campaign_split(campaign)["variants"],
                campaign.organization_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        selections = {(w.id, d.id) for w, d in resolved}
    else:
        selections = {(campaign.workflow_id, None)}
    for workflow_id, definition_id in selections:
        result = await authorize_workflow_run_start(
            workflow_id=workflow_id,
            organization_id=user.selected_organization_id,
            actor_user=user,
            **({"definition_id": definition_id} if definition_id is not None else {}),
        )
        if not result.has_quota:
            raise HTTPException(
                status_code=result.status_code, detail=result.error_message
            )


@router.get("/{campaign_id}/traffic-stats")
async def get_campaign_traffic_stats(
    campaign_id: int, user: UserModel = Depends(require(Perm.CAMPAIGNS_READ))
) -> CampaignTrafficStatsResponse:
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return await traffic_stats(db_client, campaign)


@router.post("/create")
async def create_campaign(
    request: CreateCampaignRequest,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_WRITE)),
) -> CampaignResponse:
    """Create a new campaign"""
    split = None
    resolved = []
    if request.traffic_split is not None:
        split = build_split(request.traffic_split)
        try:
            resolved = await resolve_variants(
                db_client, split["variants"], user.selected_organization_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        workflow_id = primary_workflow_id(split)
        workflow = next(w for w, _ in resolved if w.id == workflow_id)
    else:
        workflow_id = request.workflow_id
        workflow = await db_client.get_workflow(
            workflow_id, organization_id=user.selected_organization_id
        )
        if not workflow:
            raise HTTPException(status_code=404, detail="Workflow not found")
    workflow_name = workflow.name

    # Resolved before the source is validated: which addresses count as
    # dialable is the provider's answer, and a PBX reaches destinations no
    # carrier would accept.
    try:
        telephony_configuration_id = await resolve_outbound_configuration_id(
            request.telephony_configuration_id,
            user.selected_organization_id,
            db=db_client,
        )
    except OutboundSetupIncompleteError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except OutboundConfigurationNotFoundError as e:
        raise HTTPException(
            status_code=400, detail="telephony_configuration_not_found"
        ) from e

    require_e164 = await requires_e164_destinations(
        telephony_configuration_id,
        user.selected_organization_id,
        db=db_client,
    )

    # Validate source data (phone_number column and format)
    sync_service = get_sync_service(request.source_type)
    validation_result = await sync_service.validate_source(
        request.source_id,
        user.selected_organization_id,
        require_e164=require_e164,
    )
    if not validation_result.is_valid:
        raise HTTPException(status_code=400, detail=validation_result.error.message)

    # All variants must be able to run every contact.
    if split is not None:
        try:
            validate_variant_templates(resolved, validation_result)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif workflow:
        from api.services.workflow.dto import ReactFlowDTO
        from api.services.workflow.workflow_graph import WorkflowGraph

        workflow_def = workflow.released_definition.workflow_json
        if workflow_def:
            try:
                dto = ReactFlowDTO(**workflow_def)
                graph = WorkflowGraph(dto, skip_instance_constraints_for={"trigger"})
                required_vars = graph.get_required_template_variables()

                if (
                    required_vars
                    and validation_result.headers
                    and validation_result.rows
                ):
                    template_validation = (
                        CampaignSourceSyncService.validate_template_columns(
                            validation_result.headers,
                            validation_result.rows,
                            required_vars,
                        )
                    )
                    if not template_validation.is_valid:
                        raise HTTPException(
                            status_code=400,
                            detail=template_validation.error.message,
                        )
            except HTTPException:
                raise
            except Exception:
                pass  # Don't block campaign creation if template extraction fails

    warnings: List[str] = []
    if request.max_concurrency is not None:
        warnings = await _validate_max_concurrency(
            request.max_concurrency,
            user.selected_organization_id,
            telephony_configuration_id,
        )

    await _validate_dial_rate(
        request.rate_limit_per_second, user.selected_organization_id
    )

    # Build retry_config dict if provided
    retry_config = None
    if request.retry_config:
        retry_config = request.retry_config.model_dump()

    # Build schedule_config dict if provided
    schedule_config = None
    if request.schedule_config:
        schedule_config = request.schedule_config.model_dump()

    # Build circuit_breaker dict if provided
    circuit_breaker_config = None
    if request.circuit_breaker:
        circuit_breaker_config = request.circuit_breaker.model_dump()

    campaign = await db_client.create_campaign(
        # Preserve source positions. The directory skips blank destinations
        # after numbering rows so history still points to the original CSV.
        source_rows=(
            (
                dict(zip(validation_result.headers, row))
                for row in validation_result.rows
            )
            if validation_result.headers and validation_result.rows
            else None
        ),
        name=request.name,
        workflow_id=workflow_id,
        traffic_split=split,
        source_type=request.source_type,
        source_id=request.source_id,
        user_id=user.id,
        organization_id=user.selected_organization_id,
        retry_config=retry_config,
        max_concurrency=request.max_concurrency,
        schedule_config=schedule_config,
        circuit_breaker=circuit_breaker_config,
        telephony_configuration_id=telephony_configuration_id,
        rate_limit_per_second=request.rate_limit_per_second,
    )

    cfg_name = await _get_telephony_configuration_name(
        campaign.telephony_configuration_id, user.selected_organization_id
    )
    return await _build_campaign_response(
        campaign,
        workflow_name,
        telephony_configuration_name=cfg_name,
        warnings=warnings,
    )


@router.get("/")
async def get_campaigns(
    user: UserModel = Depends(require(Perm.CAMPAIGNS_READ)),
    page: Annotated[int | None, Query(ge=1, le=2147483647)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    sort_by: Literal["created_at", "id", "name", "state"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> CampaignsResponse:
    """Omit page and limit to return all campaigns. Pages start at 1 and default to 50 rows."""
    if page is not None and limit is None:
        limit = 50
    page = page or 1
    campaigns, total = await db_client.get_campaigns(
        user.selected_organization_id,
        limit=limit,
        offset=(page - 1) * (limit or 0),
        sort_by=sort_by,
        sort_order=sort_order,
    )
    response = CampaignsResponse(
        campaigns=[],
        total_count=total,
        page=page,
        limit=limit,
        total_pages=(total + limit - 1) // limit if limit else int(total > 0),
    )
    if not campaigns:
        return response

    workflow_ids = list(
        {v["workflow_id"] for c in campaigns for v in campaign_split(c)["variants"]}
        | {c.workflow_id for c in campaigns}
    )
    variant_labels = await db_client.get_campaign_variant_labels(
        workflow_ids, user.selected_organization_id
    )
    workflow_map = {
        workflow_id: label["name"] for workflow_id, label in variant_labels.items()
    }

    stats_map = await db_client.get_queued_runs_stats_for_campaigns(
        [c.id for c in campaigns]
    )

    # Build {config_id: name} map by fetching all configs for the org once,
    # rather than one lookup per campaign.
    org_configs = await db_client.list_telephony_configurations(
        user.selected_organization_id
    )
    config_name_map = {cfg.id: cfg.name for cfg in org_configs}

    response.campaigns = [
        await _build_campaign_response(
            c,
            workflow_map.get(c.workflow_id, "Unknown"),
            variant_labels=variant_labels,
            executed_count=stats_map.get(c.id, {}).get("executed", 0),
            total_queued_count=stats_map.get(c.id, {}).get("total", 0),
            telephony_configuration_name=config_name_map.get(
                c.telephony_configuration_id
            ),
        )
        for c in campaigns
    ]

    return response


@router.get("/{campaign_id}")
async def get_campaign(
    campaign_id: int,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_READ)),
) -> CampaignResponse:
    """Get campaign details"""
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    workflow_name = await db_client.get_workflow_name(
        campaign.workflow_id, organization_id=user.selected_organization_id
    )

    executed, total = await _get_campaign_stats(campaign.id)
    cfg_name = await _get_telephony_configuration_name(
        campaign.telephony_configuration_id, user.selected_organization_id
    )
    return await _build_campaign_response(
        campaign,
        workflow_name or "Unknown",
        executed,
        total,
        telephony_configuration_name=cfg_name,
    )


@router.post("/{campaign_id}/start")
async def start_campaign(
    campaign_id: int,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_RUN)),
) -> CampaignResponse:
    """Start campaign execution"""
    # Block start if the org has no telephony configuration at all.
    configs = await db_client.list_telephony_configurations(
        user.selected_organization_id
    )
    if not configs:
        raise HTTPException(
            status_code=401,
            detail="You must configure telephony first by going to APP_URL/configure-telephony",
        )

    # Verify campaign exists and belongs to organization
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # Check Dograh quota before starting campaign (apply per-workflow
    # model_overrides so we evaluate the keys this campaign will use).
    await _authorize_campaign_variants(campaign, user)

    # Start the campaign using the runner service
    try:
        await campaign_runner_service.start_campaign(campaign_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Get updated campaign
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    workflow_name = await db_client.get_workflow_name(
        campaign.workflow_id, organization_id=user.selected_organization_id
    )

    executed, total = await _get_campaign_stats(campaign.id)
    cfg_name = await _get_telephony_configuration_name(
        campaign.telephony_configuration_id, user.selected_organization_id
    )
    return await _build_campaign_response(
        campaign,
        workflow_name or "Unknown",
        executed,
        total,
        telephony_configuration_name=cfg_name,
    )


@router.post("/{campaign_id}/pause")
async def pause_campaign(
    campaign_id: int,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_RUN)),
) -> CampaignResponse:
    """Pause campaign execution"""
    # Verify campaign exists and belongs to organization
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # Pause the campaign using the runner service
    try:
        await campaign_runner_service.pause_campaign(campaign_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Get updated campaign
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    workflow_name = await db_client.get_workflow_name(
        campaign.workflow_id, organization_id=user.selected_organization_id
    )

    executed, total = await _get_campaign_stats(campaign.id)
    cfg_name = await _get_telephony_configuration_name(
        campaign.telephony_configuration_id, user.selected_organization_id
    )
    return await _build_campaign_response(
        campaign,
        workflow_name or "Unknown",
        executed,
        total,
        telephony_configuration_name=cfg_name,
    )


@router.patch("/{campaign_id}")
async def update_campaign(
    campaign_id: int,
    request: UpdateCampaignRequest,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_WRITE)),
) -> CampaignResponse:
    """Update campaign settings (name, retry config, max concurrency, schedule)"""
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    if campaign.state in ["completed", "failed"]:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot update a {campaign.state} campaign",
        )

    warnings: List[str] = []
    if request.max_concurrency is not None:
        warnings = await _validate_max_concurrency(
            request.max_concurrency,
            user.selected_organization_id,
            campaign.telephony_configuration_id,
        )

    if request.rate_limit_per_second is not None:
        await _validate_dial_rate(
            request.rate_limit_per_second, user.selected_organization_id
        )

    # Build update kwargs
    update_kwargs = {}

    if request.name is not None:
        update_kwargs["name"] = request.name

    if request.rate_limit_per_second is not None:
        update_kwargs["rate_limit_per_second"] = request.rate_limit_per_second

    if request.retry_config is not None:
        update_kwargs["retry_config"] = request.retry_config.model_dump()

    metadata_patch = {}
    if "max_concurrency" in request.model_fields_set:
        metadata_patch["max_concurrency"] = request.max_concurrency
    if request.schedule_config is not None:
        metadata_patch["schedule_config"] = request.schedule_config.model_dump()
    if request.circuit_breaker is not None:
        metadata_patch["circuit_breaker"] = request.circuit_breaker.model_dump()
    if request.traffic_split is not None:
        try:
            resolved = await resolve_variants(
                db_client,
                request.traffic_split.model_dump()["variants"],
                user.selected_organization_id,
            )
            require_e164 = await requires_e164_destinations(
                campaign.telephony_configuration_id,
                user.selected_organization_id,
                db=db_client,
            )
            source = await get_sync_service(campaign.source_type).validate_source(
                campaign.source_id,
                user.selected_organization_id,
                require_e164=require_e164,
            )
            if not source.is_valid:
                raise ValueError(source.error.message)
            validate_variant_templates(resolved, source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if update_kwargs or metadata_patch or request.traffic_split is not None:
        try:
            await db_client.update_campaign_settings(
                campaign_id,
                user.selected_organization_id,
                settings=update_kwargs,
                metadata_patch=metadata_patch,
                traffic_split=request.traffic_split,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Re-fetch to return updated data
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    workflow_name = await db_client.get_workflow_name(
        campaign.workflow_id, organization_id=user.selected_organization_id
    )

    executed, total = await _get_campaign_stats(campaign.id)
    cfg_name = await _get_telephony_configuration_name(
        campaign.telephony_configuration_id, user.selected_organization_id
    )
    return await _build_campaign_response(
        campaign,
        workflow_name or "Unknown",
        executed,
        total,
        telephony_configuration_name=cfg_name,
        warnings=warnings,
    )


@router.get("/{campaign_id}/runs")
async def get_campaign_runs(
    campaign_id: int,
    page: int = Query(1, ge=1, description="Page number (starts from 1)"),
    limit: int = Query(50, ge=1, le=100, description="Number of items per page"),
    filters: Optional[str] = Query(None, description="JSON-encoded filter criteria"),
    sort_by: Optional[str] = Query(
        None, description="Field to sort by (e.g., 'duration', 'created_at')"
    ),
    sort_order: Optional[str] = Query(
        "desc", description="Sort order ('asc' or 'desc')"
    ),
    user: UserModel = Depends(require(Perm.CAMPAIGNS_READ, Perm.CALLS_READ)),
    context: AuthContext = Depends(get_auth_context),
) -> CampaignRunsResponse:
    """Get campaign workflow runs with pagination, filters and sorting"""
    offset = (page - 1) * limit

    # Parse filters if provided
    filter_criteria = []
    if filters:
        try:
            filter_criteria = json.loads(filters)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid filter format")

        # Restrict allowed filter attributes for regular users
        allowed_attributes = {
            "dateRange",
            "dispositionCode",
            "duration",
            "status",
            "tokenUsage",
        }
        for filter_item in filter_criteria:
            attribute = filter_item.get("attribute")
            if attribute and attribute not in allowed_attributes:
                raise HTTPException(
                    status_code=403, detail=f"Invalid attribute '{attribute}'"
                )

    try:
        runs, total_count = await db_client.get_campaign_runs_paginated(
            campaign_id,
            user.selected_organization_id,
            limit=limit,
            offset=offset,
            filters=filter_criteria if filter_criteria else None,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    total_pages = (total_count + limit - 1) // limit

    await record_runs(user, context, runs)
    return CampaignRunsResponse(
        runs=[run.model_dump() for run in await redact_runs(runs, context)],
        total_count=total_count,
        page=page,
        limit=limit,
        total_pages=total_pages,
    )


class RedialCampaignRequest(BaseModel):
    name: Optional[str] = Field(
        None, min_length=1, max_length=255, description="Name for the redial campaign"
    )
    retry_on_voicemail: bool = True
    retry_on_no_answer: bool = True
    retry_on_busy: bool = True
    retry_config: Optional[RetryConfigRequest] = None

    @model_validator(mode="after")
    def validate_at_least_one_reason(self):
        if not (
            self.retry_on_voicemail or self.retry_on_no_answer or self.retry_on_busy
        ):
            raise ValueError(
                "At least one of retry_on_voicemail, retry_on_no_answer, "
                "retry_on_busy must be true"
            )
        return self


@router.post("/{campaign_id}/redial")
async def redial_campaign(
    campaign_id: int,
    request: RedialCampaignRequest,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_RUN)),
) -> CampaignResponse:
    """Create a new campaign that re-dials unique subscribers from a completed
    campaign whose latest call resulted in voicemail, no-answer, or busy.

    The new campaign is created in 'created' state with queued_runs pre-seeded
    from the parent's original initial contexts. A campaign can be redialed at
    most once.
    """
    parent = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not parent:
        raise HTTPException(status_code=404, detail="Campaign not found")

    if parent.state != "completed":
        raise HTTPException(
            status_code=400,
            detail=f"Only completed campaigns can be redialed (current state: {parent.state})",
        )

    parent_meta = parent.orchestrator_metadata or {}
    if parent_meta.get("redialed_campaign_id"):
        raise HTTPException(
            status_code=400,
            detail="This campaign has already been redialed",
        )

    candidates = await db_client.get_redial_candidates(
        campaign_id=parent.id,
        include_voicemail=request.retry_on_voicemail,
        include_no_answer=request.retry_on_no_answer,
        include_busy=request.retry_on_busy,
    )
    if not candidates:
        raise HTTPException(
            status_code=400,
            detail="No subscribers match the selected redial criteria",
        )

    queued_runs_data = [
        {
            "campaign_id": 0,  # replaced inside create_redial_campaign
            "source_uuid": c["source_uuid"],
            "context_variables": c["context_variables"],
            "state": "queued",
        }
        for c in candidates
    ]

    retry_config = (
        request.retry_config.model_dump()
        if request.retry_config
        else parent.retry_config
    )
    new_name = request.name or f"{parent.name} (Redial)"

    try:
        child = await db_client.create_redial_campaign(
            parent_campaign=parent,
            new_name=new_name,
            retry_config=retry_config,
            queued_runs_data=queued_runs_data,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    workflow_name = await db_client.get_workflow_name(
        child.workflow_id, organization_id=user.selected_organization_id
    )
    executed, total = await _get_campaign_stats(child.id)
    cfg_name = await _get_telephony_configuration_name(
        child.telephony_configuration_id, user.selected_organization_id
    )
    return await _build_campaign_response(
        child,
        workflow_name or "Unknown",
        executed,
        total,
        telephony_configuration_name=cfg_name,
    )


@router.post("/{campaign_id}/resume")
async def resume_campaign(
    campaign_id: int,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_RUN)),
) -> CampaignResponse:
    """Resume a paused campaign"""
    # Block resume if the org has no telephony configuration at all.
    configs = await db_client.list_telephony_configurations(
        user.selected_organization_id
    )
    if not configs:
        raise HTTPException(
            status_code=401,
            detail="You must configure telephony first by going to APP_URL/configure-telephony",
        )

    # Verify campaign exists and belongs to organization
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # Check Dograh quota before resuming campaign (apply per-workflow
    # model_overrides so we evaluate the keys this campaign will use).
    await _authorize_campaign_variants(campaign, user)

    # Resume the campaign using the runner service
    try:
        await campaign_runner_service.resume_campaign(campaign_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Get updated campaign
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    workflow_name = await db_client.get_workflow_name(
        campaign.workflow_id, organization_id=user.selected_organization_id
    )

    executed, total = await _get_campaign_stats(campaign.id)
    cfg_name = await _get_telephony_configuration_name(
        campaign.telephony_configuration_id, user.selected_organization_id
    )
    return await _build_campaign_response(
        campaign,
        workflow_name or "Unknown",
        executed,
        total,
        telephony_configuration_name=cfg_name,
    )


@router.get("/{campaign_id}/progress")
async def get_campaign_progress(
    campaign_id: int,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_READ)),
) -> CampaignProgressResponse:
    """Get current campaign progress and statistics"""
    # Verify campaign exists and belongs to organization
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # Get progress from runner service
    try:
        progress = await campaign_runner_service.get_campaign_status(campaign_id)
        return CampaignProgressResponse(**progress)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class CampaignSourceDownloadResponse(BaseModel):
    download_url: str
    expires_in: int


@router.get("/{campaign_id}/source-download-url")
async def get_campaign_source_download_url(
    campaign_id: int,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_READ)),
) -> CampaignSourceDownloadResponse:
    """Get presigned download URL for campaign CSV source file
    Validates that the campaign belongs to the user's organization for security.
    """
    # Verify campaign exists and belongs to organization
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # Only generate download URL for CSV files
    if campaign.source_type != "csv":
        raise HTTPException(
            status_code=400,
            detail=f"Download URL only available for CSV sources. This campaign uses {campaign.source_type}",
        )

    # Verify the file key belongs to the user's organization
    # File key format: campaigns/{org_id}/{uuid}_{filename}.csv
    if not is_organization_storage_key(
        campaign.source_id, user.selected_organization_id, CAMPAIGNS_PREFIX
    ):
        raise HTTPException(
            status_code=403,
            detail="Access denied: Source file does not belong to your organization",
        )

    await record_access(
        user, "campaign_source", [campaign.id], action="signed_download"
    )
    expires_in = download_expiration()
    try:
        download_url = await storage_fs.aget_signed_url(
            campaign.source_id, expiration=expires_in
        )
    except Exception as exc:
        logger.error(
            "Failed to sign campaign source for campaign {} ({})",
            campaign_id,
            storage_error_details(exc),
        )
        raise HTTPException(500, "Failed to generate download URL") from None
    if not download_url:
        logger.error("Storage returned no download URL for campaign {}", campaign_id)
        raise HTTPException(500, "Failed to generate download URL")
    return CampaignSourceDownloadResponse(
        download_url=download_url, expires_in=expires_in
    )


@router.get("/{campaign_id}/report")
async def download_campaign_report(
    campaign_id: int,
    user: UserModel = Depends(require(Perm.CAMPAIGNS_READ, Perm.CALLS_CONTENT_READ)),
    start_date: Optional[datetime] = Query(
        None, description="Filter runs created on or after this datetime (ISO 8601)"
    ),
    end_date: Optional[datetime] = Query(
        None, description="Filter runs created on or before this datetime (ISO 8601)"
    ),
) -> StreamingResponse:
    """Download a CSV report of completed campaign runs."""
    campaign = await db_client.get_campaign(campaign_id, user.selected_organization_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    await record_access(user, "campaign", [campaign_id], action="export")
    output, filename = await generate_campaign_report_csv(
        campaign_id, start_date=start_date, end_date=end_date
    )

    return StreamingResponse(
        output,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
