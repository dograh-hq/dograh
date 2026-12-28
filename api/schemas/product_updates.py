import re
from datetime import datetime
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, Field, field_validator

from api.schemas.onboarding_state import OnboardingState
from api.schemas.product_update_catalog import ProductUpdateContent
from api.services.entitlements import Feature


class ProductUpdateDraft(ProductUpdateContent):
    required_feature: Feature | None = None
    # Accept a pasted link, but store and render only a validated YouTube ID.
    youtube_id: str | None = Field(
        default=None, validation_alias="video_url", max_length=2048
    )

    @field_validator("youtube_id")
    @classmethod
    def parse_video_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        host = url.netloc.lower()
        video_id = ""
        if host == "youtu.be":
            video_id = url.path.removeprefix("/")
        elif (
            host in {"youtube.com", "www.youtube.com", "m.youtube.com"}
            and url.path == "/watch"
        ):
            video_id = parse_qs(url.query).get("v", [""])[0]
        elif host in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "www.youtube-nocookie.com",
        } and (match := re.fullmatch(r"/(?:embed|shorts|live)/([^/]+)", url.path)):
            video_id = match[1]
        if url.scheme != "https" or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            raise ValueError("Paste a valid HTTPS YouTube video link.")
        return video_id


class ProductUpdate(ProductUpdateContent):
    id: int
    published_at: datetime
    is_new: bool = False
    locked: bool = False


class ProductUpdateFeed(BaseModel):
    items: list[ProductUpdate]
    has_more: bool
    can_publish: bool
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
