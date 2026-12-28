from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from loguru import logger

from api.db import db_client
from api.db.models import UserModel
from api.schemas.onboarding_state import OnboardingState
from api.schemas.product_update_catalog import (
    ProductUpdateCatalog,
    ProductUpdateContent,
)
from api.schemas.product_updates import (
    ProductUpdate,
    ProductUpdateAcknowledgement,
    ProductUpdateDraft,
    ProductUpdateFeed,
    ProductUpdateStatus,
)
from api.services.auth.depends import get_superuser, get_workspace_user
from api.services.product_updates import update_audience, updates_mode
from api.services.user_onboarding import get_onboarding_state, record_product_updates

router = APIRouter(prefix="/updates", tags=["product updates"])
PAGE_SIZE = 10
PostId = Annotated[int, Path(gt=0, le=2147483647)]


async def _reader(user: Annotated[UserModel, Depends(get_workspace_user)]) -> UserModel:
    # A workspace key must not expose or change its creator's personal state.
    if getattr(user, "api_key_id", None) is not None:
        raise HTTPException(403, "Sign in to view product updates.")
    return user


Reader = Annotated[UserModel, Depends(_reader)]


async def _publisher(user: Annotated[UserModel, Depends(get_superuser)]) -> UserModel:
    if updates_mode() != "publisher":
        raise HTTPException(403, "Publishing is disabled on this installation.")
    return user


Publisher = Annotated[UserModel, Depends(_publisher)]


@router.get("/catalog")
async def public_product_update_catalog() -> ProductUpdateCatalog:
    """Public content only. Never serialize a user's feed or onboarding state here."""
    if updates_mode() != "publisher":
        raise HTTPException(404, "Catalog not available.")
    return await db_client.product_update_catalog()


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
        return ProductUpdateFeed(
            items=[], has_more=False, can_publish=False, new_count=0
        )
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
        can_publish=audience.publisher and bool(user.is_superuser),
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


@router.post("/preview")
async def preview_product_update(
    draft: ProductUpdateDraft, user: Publisher
) -> ProductUpdateContent:
    return ProductUpdateContent(**draft.model_dump())


@router.post("", status_code=201)
async def publish_product_update(
    draft: ProductUpdateDraft, user: Publisher
) -> ProductUpdate:
    post = await db_client.publish_product_update(**draft.model_dump())
    logger.info("Superuser {} published product update {}", user.id, post.id)
    return ProductUpdate.model_validate(post)


@router.put("/{post_id}")
async def edit_product_update(
    post_id: PostId, draft: ProductUpdateDraft, user: Publisher
) -> ProductUpdate:
    post = await db_client.edit_product_update(post_id, **draft.model_dump())
    if not post:
        raise HTTPException(404, "Update not found.")
    logger.info("Superuser {} edited product update {}", user.id, post.id)
    return ProductUpdate.model_validate(post)


@router.delete("/{post_id}", status_code=204)
async def withdraw_product_update(post_id: PostId, user: Publisher):
    post = await db_client.edit_product_update(post_id, withdrawn_at=datetime.now(UTC))
    if not post:
        raise HTTPException(404, "Update not found.")
    logger.info("Superuser {} withdrew product update {}", user.id, post.id)
