from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from api.db import db_client
from api.db.models import UserModel
from api.schemas.onboarding_state import OnboardingState
from api.schemas.product_updates import (
    ProductUpdate,
    ProductUpdateAcknowledgement,
    ProductUpdateFeed,
    ProductUpdateStatus,
)
from api.services.auth.depends import get_workspace_user
from api.services.product_updates import update_audience, updates_mode
from api.services.user_onboarding import get_onboarding_state, record_product_updates

router = APIRouter(prefix="/updates", tags=["product updates"])
PAGE_SIZE = 10


async def _reader(user: Annotated[UserModel, Depends(get_workspace_user)]) -> UserModel:
    # A workspace key must not expose or change its creator's personal state.
    if getattr(user, "api_key_id", None) is not None:
        raise HTTPException(403, "Sign in to view product updates.")
    return user


Reader = Annotated[UserModel, Depends(_reader)]


@router.get("/status")
async def product_update_status(user: Reader) -> ProductUpdateStatus:
    if updates_mode() == "disabled":
        return ProductUpdateStatus()
    state = await get_onboarding_state(user.id)
    status = await db_client.get_product_update_status(
        user,
        state.updates_seen_through,
        state.updates_dismissed_through,
        await update_audience(user),
    )
    if not status:
        return ProductUpdateStatus()
    count, notice_count, latest_id, title = status
    return ProductUpdateStatus(
        new_count=count,
        latest_id=latest_id,
        latest_title=title,
        notice_count=notice_count,
    )


@router.get("")
async def list_product_updates(
    user: Reader, before_id: int | None = Query(None, gt=0, le=2147483647)
) -> ProductUpdateFeed:
    if updates_mode() == "disabled":
        return ProductUpdateFeed(items=[], has_more=False, new_count=0)
    audience = await update_audience(user)
    state = await get_onboarding_state(user.id)
    posts, new_count, latest_unread_id = await db_client.list_product_updates(
        user, state.updates_seen_through, before_id, PAGE_SIZE + 1, audience
    )
    return ProductUpdateFeed(
        items=[
            ProductUpdate.model_validate(post).model_copy(
                update={"is_new": new, "locked": locked}
            )
            for post, new, locked in posts[:PAGE_SIZE]
        ],
        has_more=len(posts) > PAGE_SIZE,
        new_count=new_count,
        latest_unread_id=latest_unread_id,
    )


@router.post("/acknowledge")
async def acknowledge_product_updates(
    request: ProductUpdateAcknowledgement, user: Reader
) -> OnboardingState:
    result = await record_product_updates(user, request)
    if result is None:
        raise HTTPException(404, "Update not found.")
    return result
