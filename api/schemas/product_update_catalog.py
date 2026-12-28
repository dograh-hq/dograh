"""Public feed contract shared by subscribers and release builds.

Keep this module independent of the application, database and credentials.
"""

from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

MAX_CATALOG_BYTES = 3_000_000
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

    @classmethod
    def from_snapshot(cls, data: bytes) -> Self:
        """A release must account for both launch posts, even if withdrawn."""
        if len(data) > MAX_CATALOG_BYTES:
            raise ValueError("Product updates snapshot exceeds size limit")
        catalog = cls.model_validate_json(data)
        ids = {item.id for item in catalog.items}.union(catalog.withdrawn_ids)
        if not {1, 2}.issubset(ids):
            raise ValueError("Incomplete product updates snapshot")
        return catalog
