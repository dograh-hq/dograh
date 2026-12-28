import re
from datetime import datetime
from typing import Annotated, Literal, Self
from urllib.parse import parse_qs, urlsplit

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from api.schemas.onboarding_state import OnboardingState
from api.services.entitlements import Feature

CatalogId = Annotated[int, Field(strict=True, gt=0, le=2147483647)]


class ProductUpdateContent(BaseModel):
    model_config = ConfigDict(
        str_strip_whitespace=True, extra="forbid", from_attributes=True
    )

    title: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=3000)
    category: Literal["Feature", "Improvement", "Fix"]
    docs_url: str | None = Field(default=None, max_length=2048)
    youtube_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{11}$")

    audience: Literal["all", "cloud", "self_hosted"] = "all"
    min_version: str | None = Field(
        default=None, pattern=r"^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$"
    )
    # Allow older releases to display a locked badge for future features.
    required_feature: str | None = Field(
        default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$"
    )
    notify: bool = Field(default=True, strict=True)

    @field_validator("title", "body", "docs_url")
    @classmethod
    def validate_text(cls, value: str | None) -> str | None:
        if value and "\x00" in value:
            raise ValueError("Remove the null character.")
        return value

    @field_validator("docs_url")
    @classmethod
    def validate_docs_url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("https://docs.dograh.com/"):
            raise ValueError("Use a link starting with https://docs.dograh.com/")
        return value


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


class CatalogItem(ProductUpdateContent):
    id: CatalogId
    published_at: AwareDatetime
    revision: CatalogId


class ProductUpdateCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1]
    items: list[CatalogItem]
    withdrawn_ids: list[CatalogId]

    @model_validator(mode="after")
    def unique_ids(self) -> Self:
        ids = [post.id for post in self.items] + self.withdrawn_ids
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate product update ID")
        return self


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
