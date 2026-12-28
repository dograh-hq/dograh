from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Integer, func, select
from sqlalchemy.dialects.postgresql import ARRAY, insert

from api.db.base_client import BaseDBClient
from api.db.models import ProductUpdateModel as Post
from api.db.models import UserModel
from api.schemas.product_update_catalog import CatalogItem, ProductUpdateCatalog


@dataclass(frozen=True)
class UpdateAudience:
    publisher: bool
    hosted: bool
    version: tuple[int, ...] | None
    features: frozenset[str]

    def visible(self):
        audience = "cloud" if self.hosted else "self_hosted"
        version_ok = Post.min_version.is_(None)
        if self.version:
            version_ok |= func.string_to_array(Post.min_version, ".").cast(
                ARRAY(Integer)
            ) <= list(self.version)
        return Post.audience.in_(["all", audience]) & version_ok

    def active(self):
        source = (
            Post.source_id.is_(None) if self.publisher else Post.source_id.is_not(None)
        )
        return source & Post.withdrawn_at.is_(None)

    def locked(self):
        return Post.required_feature.is_not(None) & Post.required_feature.not_in(
            self.features
        )

    def unread(self, user: UserModel, after_id: int):
        criteria = (Post.id > after_id) & Post.notify & ~self.locked()
        if user.created_at:
            criteria &= Post.published_at > user.created_at
        return criteria


class ProductUpdateClient(BaseDBClient):
    async def get_product_update_status(
        self,
        user: UserModel,
        seen_through: int,
        dismissed_through: int,
        audience: UpdateAudience,
    ) -> tuple[int, int, int, str] | None:
        """Count and choose the latest eligible notice in the same snapshot."""
        unread = audience.unread(user, seen_through)
        pending = unread & (Post.id > dismissed_through)
        query = (
            select(
                Post.id,
                Post.title,
                func.count().filter(unread).over().label("unread"),
                func.count().filter(pending).over().label("pending"),
            )
            .where(audience.active(), audience.visible())
            .order_by(pending.desc(), Post.id.desc())
            .limit(1)
        )
        async with self.async_session() as session:
            row = (await session.execute(query)).first()
            return (row.unread, row.pending, row.id, row.title) if row else None

    async def list_product_updates(
        self,
        user: UserModel,
        seen_through: int,
        before_id: int | None,
        limit: int,
        audience: UpdateAudience,
    ) -> tuple[list[tuple[Post, bool, bool]], int, int | None]:
        visible = audience.visible()
        unread = visible & audience.unread(user, seen_through)
        # Count and acknowledge across the eligible feed, independent of the
        # page boundary or extra posts an editor can manage.
        summary = (
            select(
                func.count().label("new_count"),
                func.max(Post.id).label("latest_unread_id"),
            )
            .where(audience.active(), unread)
            .subquery()
        )
        page = audience.active()
        if not (audience.publisher and user.is_superuser):
            page &= visible
        if before_id is not None:
            page &= Post.id < before_id
        # Read the page and summary in one snapshot. Starting from the single
        # aggregate row keeps the summary available even on an empty page.
        query = (
            select(
                Post,
                unread,
                audience.locked(),
                summary.c.new_count,
                summary.c.latest_unread_id,
            )
            .select_from(summary)
            .outerjoin(Post, page)
            .order_by(Post.id.desc())
            .limit(limit)
        )
        async with self.async_session() as session:
            rows = (await session.execute(query)).all()
            items = [
                (post, new, locked)
                for post, new, locked, _, _ in rows
                if post is not None
            ]
            return items, rows[0].new_count, rows[0].latest_unread_id

    async def product_update_catalog(self) -> ProductUpdateCatalog:
        async with self.async_session() as session:
            posts = (
                await session.scalars(
                    select(Post).where(Post.source_id.is_(None)).order_by(Post.id)
                )
            ).all()
            return ProductUpdateCatalog(
                schema_version=1,
                items=[
                    CatalogItem.model_validate(p) for p in posts if not p.withdrawn_at
                ],
                withdrawn_ids=[p.id for p in posts if p.withdrawn_at],
            )

    async def initialize_product_update_publisher(
        self, catalog: ProductUpdateCatalog
    ) -> None:
        """Seed missing reserved IDs, preserving all edits and withdrawals."""
        async with self.async_session() as session:
            # A manual post can arrive before the first worker starts. Check
            # each reserved ID atomically, even if the publisher is non-empty.
            await session.execute(
                insert(Post)
                .values([item.model_dump() for item in catalog.items])
                .on_conflict_do_nothing(index_elements=[Post.id])
            )
            await session.commit()

    async def import_product_updates(self, catalog: ProductUpdateCatalog) -> None:
        """Apply a validated snapshot atomically without changing local read cursors."""
        async with self.async_session() as session:
            # Multiple ARQ workers may start concurrently. Assign local IDs in
            # publication order once and never let an old image undo a withdrawal.
            await session.execute(select(func.pg_advisory_xact_lock(730021)))
            existing = {
                p.source_id: p
                for p in await session.scalars(
                    select(Post).where(Post.source_id.is_not(None))
                )
            }
            for item in sorted(catalog.items, key=lambda p: p.id):
                post = existing.get(item.id)
                if post and (post.withdrawn_at or post.revision >= item.revision):
                    continue
                fields = item.model_dump(exclude={"id"})
                if not post:
                    session.add(Post(source_id=item.id, **fields))
                else:
                    for name, value in fields.items():
                        setattr(post, name, value)
            for source_id in catalog.withdrawn_ids:
                post = existing.get(source_id)
                if not post:
                    # Tombstone for a release withdrawn before our first sync.
                    post = Post(source_id=source_id, title="", body="", category="Fix")
                    session.add(post)
                if not post.withdrawn_at:
                    post.withdrawn_at = datetime.now(UTC)
                    post.title = post.body = ""
                    post.youtube_id = post.docs_url = None
            await session.commit()

    async def can_acknowledge_product_update(
        self, user: UserModel, post_id: int, audience: UpdateAudience
    ) -> bool:
        # Use the same eligibility as the badge, even for catalog editors.
        # Ignore the current cursor so retries from another tab are idempotent.
        query = select(Post.id).where(
            Post.id == post_id,
            audience.active(),
            audience.visible(),
            audience.unread(user, after_id=0),
        )
        async with self.async_session() as session:
            return await session.scalar(query) is not None

    async def publish_product_update(self, **fields) -> Post:
        async with self.async_session() as session:
            post = Post(**fields)
            session.add(post)
            await session.commit()
            await session.refresh(post)
            return post

    async def edit_product_update(self, post_id: int, **fields) -> Post | None:
        async with self.async_session() as session:
            post = await session.scalar(
                select(Post)
                .where(
                    Post.id == post_id,
                    Post.source_id.is_(None),
                    Post.withdrawn_at.is_(None),
                )
                .with_for_update()
            )
            if post is None:
                return None
            for name, value in fields.items():
                setattr(post, name, value)
            post.revision += 1
            await session.commit()
            await session.refresh(post)
            return post
