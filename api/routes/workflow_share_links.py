"""Publisher-only management of independent public agent links."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from api.db import db_client
from api.db.models import EmbedTokenModel, UserModel, WorkflowModel
from api.enums import PostHogEvent
from api.services import account_policy
from api.services.authz.context import require
from api.services.authz.permissions import Perm
from api.services.posthog_tenant import capture_tenant_event
from api.services.workflow.embed_context import (
    MAX_CONTEXT_VARIABLES,
    MAX_TOTAL_BYTES,
    MAX_VALUE_LENGTH,
)
from api.services.workflow.embed_session_service import require_embed_creator
from api.services.workflow.share_links import (
    legacy_limit_reached,
    link_name,
    require_shareable,
    suggested_variables,
    valid_variable,
)
from api.services.workflow.share_logos import (
    LOGO_ID_PATTERN,
    MAX_LOGO_BYTES,
    logo_data_url,
    require_logo,
    store_logo,
)

router = APIRouter(prefix="/workflow/{workflow_id}/share-links")
LogoId = Annotated[str, StringConstraints(pattern=LOGO_ID_PATTERN)]


class ShareLinkSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(
        min_length=1, max_length=80, description="Private workspace label"
    )
    display_name: str = Field(default="", max_length=80)
    description: str = Field(default="", max_length=240)
    logo_id: LogoId | None = None
    context: dict[str, str] = Field(
        default_factory=dict, max_length=MAX_CONTEXT_VARIABLES
    )

    @field_validator("context")
    @classmethod
    def validate_context(cls, context: dict[str, str]) -> dict[str, str]:
        for key, value in context.items():
            if not valid_variable(key):
                raise ValueError(f"Invalid or reserved variable name: {key}")
            if not value or len(value) > MAX_VALUE_LENGTH:
                raise ValueError(
                    f"Provide a value of up to {MAX_VALUE_LENGTH} characters for {key}."
                )
        if len(json.dumps(context, ensure_ascii=False).encode()) > MAX_TOTAL_BYTES:
            raise ValueError("Context exceeds 8 KB.")
        return context


class ShareLinkToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool


class ShareLink(ShareLinkSettings):
    id: int
    token: str
    active: bool
    unavailable: bool
    calls: int


class ShareLinks(BaseModel):
    agent_name: str
    links: list[ShareLink]
    variables: list[str]


async def _workflow(workflow_id: int, user: UserModel) -> WorkflowModel:
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(404, "Agent not found.")
    return workflow


async def _check_owner(link: EmbedTokenModel) -> None:
    if legacy_limit_reached(link):
        raise HTTPException(
            409, "This link has ended. Duplicate it to create a new link."
        )
    try:
        await require_embed_creator(link)
    except HTTPException as exc:
        if exc.status_code not in (401, 403):
            raise
        raise HTTPException(
            409,
            "The link creator no longer has access. Duplicate this link to share again.",
        ) from exc


@router.post("/logos", status_code=201)
async def upload_share_logo(
    workflow_id: int,
    file: UploadFile,
    user: Annotated[UserModel, Depends(require(Perm.WORKFLOWS_PUBLISH))],
) -> str:
    workflow = await _workflow(workflow_id, user)
    return await store_logo(
        workflow.organization_id, workflow.id, await file.read(MAX_LOGO_BYTES + 1)
    )


@router.get("/logos/{logo_id}")
async def get_share_logo(
    workflow_id: int,
    logo_id: LogoId,
    response: Response,
    user: Annotated[UserModel, Depends(require(Perm.WORKFLOWS_PUBLISH))],
) -> str:
    """Let a publisher preview a saved logo even when the share is off."""
    workflow = await _workflow(workflow_id, user)
    logo = await logo_data_url(workflow.organization_id, workflow.id, logo_id)
    if not logo:
        raise HTTPException(404, "Logo unavailable.")
    response.headers["Cache-Control"] = "private, no-store"
    return logo


@router.get("")
async def list_share_links(
    workflow_id: int,
    user: Annotated[UserModel, Depends(require(Perm.WORKFLOWS_PUBLISH))],
) -> ShareLinks:
    workflow = await _workflow(workflow_id, user)
    links = []
    owners = {}
    for link, calls in await db_client.list_share_links(
        workflow_id, workflow.organization_id
    ):
        if link.created_by not in owners:
            try:
                await require_embed_creator(link)
                owners[link.created_by] = True
            except HTTPException as exc:
                if exc.status_code not in (401, 403):
                    raise
                owners[link.created_by] = False
        unavailable = not owners[link.created_by] or legacy_limit_reached(link)
        settings = link.settings or {}
        links.append(
            ShareLink(
                id=link.id,
                name=link_name(link),
                display_name=settings.get("display_name", ""),
                description=settings.get("description", ""),
                logo_id=settings.get("logo_id"),
                context=settings.get("context", {}),
                token=link.token,
                calls=calls,
                active=link.is_active,
                unavailable=unavailable,
            )
        )
    return ShareLinks(
        agent_name=workflow.name, links=links, variables=suggested_variables(workflow)
    )


@router.post("", status_code=201)
async def create_share_link(
    workflow_id: int,
    settings: ShareLinkSettings,
    user: Annotated[
        UserModel, Depends(require(Perm.WORKFLOWS_PUBLISH, Perm.CALLS_CREATE))
    ],
) -> ShareLink:
    workflow = await _workflow(workflow_id, user)
    await require_shareable(workflow)

    async def authorize_creation():
        # Recheck under the workflow lock, before consuming the creation quota.
        await require_logo(workflow.organization_id, workflow.id, settings.logo_id)
        await account_policy.consume(
            "embed.create", workflow.organization_id, user=user
        )

    link = await db_client.create_share_link(
        workflow.id,
        workflow.organization_id,
        user.id,
        settings.model_dump(),
        authorize_creation=authorize_creation,
    )
    if link is None:
        raise HTTPException(404, "Agent not found.")
    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.AGENT_LINK_CREATED,
        organization_id=workflow.organization_id,
        properties={"workflow_uuid": workflow.workflow_uuid},
    )
    return ShareLink(
        **settings.model_dump(),
        id=link.id,
        token=link.token,
        calls=0,
        active=True,
        unavailable=False,
    )


@router.patch("/{link_id}", status_code=204)
async def update_share_link(
    workflow_id: int,
    link_id: int,
    change: ShareLinkSettings | ShareLinkToggle,
    user: Annotated[UserModel, Depends(require(Perm.WORKFLOWS_PUBLISH))],
) -> None:
    workflow = await _workflow(workflow_id, user)
    active = change.active if isinstance(change, ShareLinkToggle) else None
    if active:
        await require_shareable(workflow)
    link = await db_client.update_share_link(
        workflow_id,
        workflow.organization_id,
        link_id,
        settings=(
            change.model_dump(exclude_unset=True)
            if isinstance(change, ShareLinkSettings)
            else None
        ),
        active=active,
        validate_owner=_check_owner,
        validate_logo=require_logo,
    )
    if link is None:
        raise HTTPException(404, "Share link not found.")


@router.delete("/{link_id}", status_code=204)
async def delete_share_link(
    workflow_id: int,
    link_id: int,
    user: Annotated[UserModel, Depends(require(Perm.WORKFLOWS_PUBLISH))],
) -> None:
    await _workflow(workflow_id, user)
    if not await db_client.delete_share_link(
        workflow_id, user.selected_organization_id, link_id
    ):
        raise HTTPException(404, "Share link not found.")
