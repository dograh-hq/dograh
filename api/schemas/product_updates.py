from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from api.schemas.onboarding_state import OnboardingState
from api.schemas.product_update_catalog import ProductUpdateContent


class ProductUpdate(ProductUpdateContent):
    id: int
    published_at: datetime
    is_new: bool = False
    locked: bool = False


class ProductUpdateFeed(BaseModel):
    items: list[ProductUpdate]
    has_more: bool
    new_count: int
    latest_unread_id: int | None = Field(
        default=None,
        description="Newest eligible unread post across all pages at the time of this response.",
    )


class ProductUpdateStatus(BaseModel):
    new_count: int = 0
    latest_id: int | None = None
    latest_title: str | None = None
    notice_count: int = 0


class ProductUpdateAcknowledgement(BaseModel):
    through_id: int = Field(gt=0, le=2147483647)
    action: Literal["seen", "dismiss"]

    def apply_to(self, state: OnboardingState) -> OnboardingState:
        merged = state.model_copy()
        if self.action == "seen":
            merged.updates_seen_through = max(
                state.updates_seen_through, self.through_id
            )
        else:
            merged.updates_dismissed_through = max(
                state.updates_dismissed_through, self.through_id
            )
        return merged
