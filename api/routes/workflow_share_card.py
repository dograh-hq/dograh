"""Share card endpoints for workflows."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from api.db import db_client
from api.db.models import EmbedTokenModel, UserModel, WorkflowModel
from api.enums import EmbedTokenKind, PostHogEvent
from api.services.authz.context import require
from api.services.authz.permissions import Perm
from api.services.posthog_tenant import capture_tenant_event
from api.services.workflow.share_card import (
    CARD_COLORS,
    CARD_MAX_TALKS,
    CARD_SHARER_MAX_LENGTH,
    CARD_TITLE_MAX_LENGTH,
    CardColor,
    CardStatus,
    card_status,
    get_card,
    issue_card,
)

router = APIRouter(prefix="/workflow")


class ShareCardUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=CARD_TITLE_MAX_LENGTH)
    color: CardColor | None = None
    # Shown on the card as who shared it. Empty removes it.
    sharer: str | None = Field(default=None, max_length=CARD_SHARER_MAX_LENGTH)
    # Starts a fresh count of this many talks.
    talks: int | None = Field(default=None, ge=1, le=CARD_MAX_TALKS)

    @field_validator("title", "sharer")
    @classmethod
    def _tidy(cls, value: str | None) -> str | None:
        return None if value is None else " ".join(value.split())

    @field_validator("title")
    @classmethod
    def _require_title(cls, value: str | None) -> str | None:
        if value == "":
            raise ValueError("must not be blank")
        return value


class ShareCardResponse(BaseModel):
    token: str
    status: CardStatus
    title: str
    color: str
    colors: list[str]
    sharer: str
    talks: int
    talks_used: int
    talks_limit: int
    expires_at: datetime


def _to_response(card: EmbedTokenModel) -> ShareCardResponse:
    settings = card.settings
    return ShareCardResponse(
        token=card.token,
        status=card_status(card),
        title=settings["title"],
        color=settings["color"],
        colors=list(CARD_COLORS),
        sharer=settings["sharer"],
        talks=settings["talks"],
        talks_used=card.usage_count,
        talks_limit=card.usage_limit,
        expires_at=card.expires_at,
    )


async def _require_workflow(workflow_id: int, user: UserModel) -> WorkflowModel:
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if not workflow:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )
    return workflow


@router.get("/{workflow_id}/share-card")
async def get_share_card(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
) -> ShareCardResponse | None:
    """Get the workflow's share card, whether or not it can still be used."""
    await _require_workflow(workflow_id, user)
    card = await get_card(workflow_id, user.selected_organization_id)
    return _to_response(card) if card else None


@router.post("/{workflow_id}/share-card")
async def create_share_card(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_PUBLISH)),
) -> ShareCardResponse:
    """Create the workflow's share card, ready to use.

    A live card is returned unchanged. One that is off, expired or used up gets
    a fresh set of talks and a new end date, and keeps its look.
    """
    workflow = await _require_workflow(workflow_id, user)
    card = await get_card(workflow_id, user.selected_organization_id)
    if card and card_status(card) == "live":
        return _to_response(card)

    result = await issue_card(workflow, user, previous=card)
    if result is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )
    card, created = result
    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.AGENT_CARD_SHARED,
        organization_id=user.selected_organization_id,
        properties={
            "workflow_uuid": workflow.workflow_uuid,
            "is_new_token": created,
        },
    )
    return _to_response(card)


@router.patch("/{workflow_id}/share-card")
async def update_share_card(
    workflow_id: int,
    card_request: ShareCardUpdate,
    user: UserModel = Depends(require(Perm.WORKFLOWS_PUBLISH)),
) -> ShareCardResponse:
    """Change the card. The link and QR code stay the same."""
    await _require_workflow(workflow_id, user)
    card = await db_client.update_embed_token_settings(
        workflow_id,
        user.selected_organization_id,
        card_request.model_dump(exclude_none=True),
        kind=EmbedTokenKind.CARD.value,
        additional_uses=card_request.talks,
    )
    if card is None:
        raise HTTPException(status_code=404, detail="This agent has no share card")
    return _to_response(card)


@router.delete("/{workflow_id}/share-card")
async def turn_off_share_card(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_PUBLISH)),
) -> ShareCardResponse:
    """Stop the card from starting new calls. The website widget is unaffected."""
    await _require_workflow(workflow_id, user)
    await db_client.deactivate_workflow_embed_tokens(
        workflow_id,
        user.selected_organization_id,
        kind=EmbedTokenKind.CARD.value,
    )
    card = await get_card(workflow_id, user.selected_organization_id)
    if card is None:
        raise HTTPException(status_code=404, detail="This agent has no share card")
    return _to_response(card)
