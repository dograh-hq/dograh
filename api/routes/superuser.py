import json
import secrets
from datetime import datetime
from typing import Annotated, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from loguru import logger
from pydantic import BaseModel, Field

from api.db import db_client
from api.db.models import UserModel
from api.routes.secret_safe import SecretSafeRoute
from api.services.auth import impersonation
from api.services.auth.depends import get_superuser
from api.services.auth.stack_auth import (
    StackAuthUserSearchError,
    stackauth,
)

router = APIRouter(prefix="/superuser", tags=["superuser"], route_class=SecretSafeRoute)


class ImpersonateRequest(BaseModel):
    """Request payload for superadmin impersonation.

    ``provider_user_id``, ``user_id``, or ``email`` may be supplied. If more
    than one is provided, ``provider_user_id`` takes precedence, followed by
    ``user_id`` and then ``email``.
    """

    destination: str = Field(max_length=255)
    challenge: str = Field(pattern=r"^[a-f0-9]{64}$")
    provider_user_id: str | None = None
    user_id: int | None = None
    email: str | None = None


class ImpersonateResponse(BaseModel):
    code: str


class RedeemImpersonationRequest(BaseModel):
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    verifier: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    destination: str = Field(max_length=255)
    project_id: str = Field(max_length=255)


class RedeemImpersonationResponse(BaseModel):
    refresh_token: str


class SuperuserWorkflowRunResponse(BaseModel):
    id: int
    name: str
    workflow_id: int
    workflow_name: Optional[str]
    user_id: Optional[int]
    organization_id: Optional[int]
    organization_name: Optional[str]
    mode: str
    is_completed: bool
    recording_url: Optional[str]
    transcript_url: Optional[str]
    usage_info: Optional[dict]
    cost_info: Optional[dict]
    initial_context: Optional[dict]
    gathered_context: Optional[dict]
    created_at: datetime


class SuperuserWorkflowRunsListResponse(BaseModel):
    workflow_runs: List[SuperuserWorkflowRunResponse]
    total_count: int
    page: int
    limit: int
    total_pages: int


@router.post("/impersonate")
async def impersonate(
    request: ImpersonateRequest,
    response: Response,
    user: Annotated[UserModel, Depends(get_superuser)],
) -> ImpersonateResponse:
    """Authorize one browser-bound handoff. Only the destination can redeem it."""
    response.headers["Cache-Control"] = "no-store"
    target = None
    outcome = "failed"
    try:
        provider_user_id = await _resolve_target(request)
        try:
            target = str(UUID(provider_user_id))
        except ValueError:
            raise HTTPException(400, "Invalid Stack user ID.") from None
        code = await impersonation.issue_grant(
            actor_id=user.id,
            target=target,
            destination=request.destination,
            challenge=request.challenge,
        )
        outcome = "authorized"
        return ImpersonateResponse(code=code)
    finally:
        # Never log the request, email, session tokens or provider error body.
        logger.bind(
            security_event="superuser_impersonation",
            actor_user_id=user.id,
            target_provider_id=target,
            outcome=outcome,
        ).warning("Superuser impersonation {}", outcome)


async def _resolve_target(request: ImpersonateRequest) -> str:
    provider_user_id = (
        request.provider_user_id.strip() if request.provider_user_id else None
    ) or None
    email = request.email.strip().lower() if request.email else None

    # ------------------------------------------------------------------
    # Fallback: resolve provider_user_id from internal ``user_id`` or email.
    # ------------------------------------------------------------------
    if provider_user_id is None:
        if request.user_id is not None:
            db_user = await db_client.get_user_by_id(request.user_id)

            if db_user is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"User with ID {request.user_id} not found.",
                )

            provider_user_id = db_user.provider_id
        elif email:
            db_user = await db_client.get_user_by_email(email)

            if db_user is not None:
                provider_user_id = db_user.provider_id
            else:
                try:
                    stack_users = await stackauth.find_users_by_email(email)
                except StackAuthUserSearchError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail="Failed to search Stack Auth users.",
                    ) from exc

                if len(stack_users) == 1 and isinstance(stack_users[0].get("id"), str):
                    provider_user_id = stack_users[0]["id"]
                elif len(stack_users) > 1:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Multiple Stack Auth users matched that email.",
                    )
                else:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"User with email {email} not found.",
                    )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "One of 'provider_user_id', 'user_id', or 'email' must be provided."
                ),
            )

    return provider_user_id


def require_impersonation_server(authorization: str = Header(default="")) -> None:
    expected = f"Bearer {impersonation.exchange_secret()}"
    if not secrets.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(403, "Impersonation server authentication required.")


@router.post(
    "/impersonate/redeem", dependencies=[Depends(require_impersonation_server)]
)
async def redeem_impersonation(
    request: RedeemImpersonationRequest, response: Response
) -> RedeemImpersonationResponse:
    """For destination servers only. Never forward this response to the browser."""
    response.headers["Cache-Control"] = "no-store"
    token = await impersonation.redeem_grant(
        code=request.code,
        verifier=request.verifier,
        destination=request.destination,
        project_id=request.project_id,
    )
    return RedeemImpersonationResponse(refresh_token=token)


@router.get("/workflow-runs")
async def get_workflow_runs(
    page: int = Query(1, ge=1, description="Page number (starts from 1)"),
    limit: int = Query(50, ge=1, le=100, description="Number of items per page"),
    filters: Optional[str] = Query(None, description="JSON-encoded filter criteria"),
    sort_by: Optional[str] = Query(
        None, description="Field to sort by (e.g., 'duration', 'created_at')"
    ),
    sort_order: Optional[str] = Query(
        "desc", description="Sort order ('asc' or 'desc')"
    ),
    user: UserModel = Depends(get_superuser),
) -> SuperuserWorkflowRunsListResponse:
    """
    Get paginated list of all workflow runs with organization information.
    Requires superuser privileges.

    Filters should be provided as a JSON-encoded array of filter criteria.
    Example: [{"field": "id", "type": "number", "value": {"value": 680}}]
    """
    offset = (page - 1) * limit

    # Parse filters if provided
    filter_criteria = None
    if filters:
        try:
            filter_criteria = json.loads(filters)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid filter format")

    # Validate sort_order
    if sort_order not in ("asc", "desc"):
        sort_order = "desc"

    workflow_runs, total_count = await db_client.get_workflow_runs_for_superadmin(
        limit=limit,
        offset=offset,
        filters=filter_criteria,
        sort_by=sort_by,
        sort_order=sort_order,
    )

    total_pages = (total_count + limit - 1) // limit  # Ceiling division

    logger.bind(
        security_event="superuser_workflow_runs",
        actor_user_id=user.id,
        workflow_run_ids=[run["id"] for run in workflow_runs],
        organization_ids=[run.get("organization_id") for run in workflow_runs],
    ).info("Superuser read workflow runs")

    return SuperuserWorkflowRunsListResponse(
        workflow_runs=[SuperuserWorkflowRunResponse(**run) for run in workflow_runs],
        total_count=total_count,
        page=page,
        limit=limit,
        total_pages=total_pages,
    )
