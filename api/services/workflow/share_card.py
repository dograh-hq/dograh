"""Share cards: a QR code that lets anyone talk to an agent, with no login.

A card is an embed token of kind ``card``. It uses the same public call
endpoints as the website widget, but is a separate secret, so turning a card off
never affects the owner's website.
"""

from datetime import UTC, datetime, timedelta
from typing import Literal, get_args

from fastapi import HTTPException

from api.db import db_client
from api.db.embed_token_client import EmbedTokenPlan
from api.db.models import EmbedTokenModel, UserModel, WorkflowModel
from api.enums import EmbedTokenKind
from api.services import account_policy
from api.services.workflow.embed_session_service import require_embed_creator

DEFAULT_CARD_TALKS = 30
CARD_MAX_TALKS = 9999
CARD_LIFETIME = timedelta(days=7)
CARD_MAX_CALL_SECONDS = 5 * 60
CARD_TITLE_MAX_LENGTH = 60
CARD_SHARER_MAX_LENGTH = 40

# Each one keeps white text readable (at least 4.5:1).
CardColor = Literal[
    "#c2410c", "#be123c", "#7e22ce", "#1d4ed8", "#0f766e", "#15803d", "#334155"
]
CARD_COLORS: tuple[str, ...] = get_args(CardColor)

CardStatus = Literal["live", "off", "expired", "used_up"]


def default_card_settings(workflow: WorkflowModel) -> dict:
    name = " ".join((workflow.name or "").split())[:CARD_TITLE_MAX_LENGTH].strip()
    return {
        "title": name or "AI agent",
        "color": CARD_COLORS[workflow.id % len(CARD_COLORS)],
        "sharer": "",
        "talks": DEFAULT_CARD_TALKS,
    }


def talks_left(card: EmbedTokenModel) -> int:
    return max(0, (card.usage_limit or 0) - card.usage_count)


async def has_working_owner(card: EmbedTokenModel) -> bool:
    """Calls run as whoever made the card, so it stops when they lose access."""
    try:
        await require_embed_creator(card)
    except HTTPException:
        return False
    return True


def card_status(card: EmbedTokenModel, *, owner_works: bool = True) -> CardStatus:
    if not card.is_active or not owner_works:
        return "off"
    if card.expires_at and card.expires_at <= datetime.now(UTC):
        return "expired"
    if talks_left(card) == 0:
        return "used_up"
    return "live"


async def get_card(workflow_id: int, organization_id: int) -> EmbedTokenModel | None:
    """The workflow's card, whether or not it can still be used."""
    cards = await db_client.get_embed_tokens_by_workflow(
        workflow_id,
        organization_id,
        active_only=False,
        kind=EmbedTokenKind.CARD.value,
    )
    return cards[0] if cards else None


async def issue_card(
    workflow: WorkflowModel, user: UserModel
) -> tuple[EmbedTokenModel, bool | None] | None:
    """Make the workflow's card, or renew one that can no longer be used.

    A renewed card keeps its look and gets fresh talks and a new end date.
    Returns the card and whether its link is new, or None in place of that when
    the card was live and left alone. Returns None if the workflow is gone.
    """
    organization_id = workflow.organization_id
    current = await get_card(workflow.id, organization_id)
    abandoned = current.id if current and not await has_working_owner(current) else None

    def plan(previous: EmbedTokenModel | None) -> EmbedTokenPlan | None:
        replace = previous is not None and previous.id == abandoned
        if previous and not replace and card_status(previous) == "live":
            return None
        settings = (previous and previous.settings) or default_card_settings(workflow)
        return EmbedTokenPlan(
            settings=settings, additional_uses=settings["talks"], replace=replace
        )

    return await db_client.publish_embed_token(
        workflow_id=workflow.id,
        organization_id=organization_id,
        created_by=user.id,
        authorize_creation=lambda: account_policy.consume(
            "embed.create", organization_id, user=user
        ),
        plan=plan,
        expires_at=datetime.now(UTC) + CARD_LIFETIME,
        kind=EmbedTokenKind.CARD.value,
    )


def card_run_annotations() -> dict:
    """Marks a run as coming from a card and caps its length."""
    return {
        "embed": {
            "source": "share_card",
            "modality": "voice",
            "max_call_seconds": CARD_MAX_CALL_SECONDS,
        }
    }


def cap_call_seconds(configured: int, annotations: dict | None) -> int:
    """The agent's own limit, or the card's when that is shorter."""
    cap = ((annotations or {}).get("embed") or {}).get("max_call_seconds")
    return min(configured, cap) if isinstance(cap, int) and cap > 0 else configured
