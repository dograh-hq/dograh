"""Database client for managing embed tokens and sessions."""

import secrets
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import List, Optional

from loguru import logger
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.base_client import BaseDBClient
from api.db.models import (
    EmbedSessionModel,
    EmbedTokenModel,
    OrganizationModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.enums import EmbedTokenKind, WorkflowRunState


class EmbedUsageUnavailable(Exception):
    """The token expired, changed ownership or ran out of uses during setup."""


@dataclass(frozen=True)
class EmbedReservation:
    token_id: int
    session_token: str
    client_ip: str | None
    user_agent: str
    origin: str
    expires_at: datetime
    # Stored on the run it creates
    annotations: dict | None = None


async def reserve_embed_use(
    session: AsyncSession,
    token_id: int,
    organization_id: int,
    *,
    workflow_id: int | None = None,
    creator_id: int | None = None,
) -> bool:
    statement = update(EmbedTokenModel).where(
        EmbedTokenModel.id == token_id,
        EmbedTokenModel.organization_id == organization_id,
        EmbedTokenModel.is_active.is_(True),
        or_(
            EmbedTokenModel.expires_at.is_(None),
            EmbedTokenModel.expires_at > datetime.now(UTC),
        ),
        or_(
            EmbedTokenModel.usage_limit.is_(None),
            EmbedTokenModel.usage_count < EmbedTokenModel.usage_limit,
        ),
    )
    if workflow_id is not None:
        statement = statement.where(
            EmbedTokenModel.workflow_id == workflow_id,
            EmbedTokenModel.created_by == creator_id,
        )
    return (
        await session.scalar(
            statement.values(usage_count=EmbedTokenModel.usage_count + 1).returning(
                EmbedTokenModel.id
            )
        )
        is not None
    )


class EmbedTokenClient(BaseDBClient):
    """Client for managing embed tokens and sessions."""

    @staticmethod
    async def _lock_embed_workflow(
        session: AsyncSession, workflow_id: int, organization_id: int
    ) -> bool:
        # Lock the parent even on first publish, when there is no token to lock.
        workflow = await session.scalar(
            select(WorkflowModel.id)
            .where(
                WorkflowModel.id == workflow_id,
                WorkflowModel.organization_id == organization_id,
            )
            .with_for_update()
        )
        return workflow is not None

    async def publish_embed_token(
        self,
        workflow_id: int,
        organization_id: int,
        created_by: int,
        *,
        authorize_creation: Callable[[], Awaitable[None]],
        allowed_domains: Optional[List[str]] = None,
        settings: Optional[dict] = None,
        usage_limit: Optional[int] = None,
        expires_at: Optional[datetime] = None,
    ) -> tuple[EmbedTokenModel, bool] | None:
        """Serialize enable, update and owner rotation with deactivation."""
        async with self.async_session() as session:
            if not await self._lock_embed_workflow(
                session, workflow_id, organization_id
            ):
                return None
            token = await session.scalar(
                select(EmbedTokenModel)
                .where(
                    EmbedTokenModel.kind == EmbedTokenKind.WIDGET.value,
                    EmbedTokenModel.workflow_id == workflow_id,
                    EmbedTokenModel.organization_id == organization_id,
                )
                .order_by(
                    EmbedTokenModel.created_at.desc().nulls_last(),
                    EmbedTokenModel.id.desc(),
                )
                .limit(1)
            )
            # Never transfer a disabled secret or its sessions to another owner.
            created = token is None or (
                not token.is_active and token.created_by != created_by
            )
            if created:
                await authorize_creation()
                token = EmbedTokenModel(
                    token=f"emb_{secrets.token_urlsafe(32)}",
                    workflow_id=workflow_id,
                    organization_id=organization_id,
                    created_by=created_by,
                )
                session.add(token)
            else:
                token.updated_at = datetime.now(UTC)
            token.allowed_domains = allowed_domains
            token.settings = settings or {}
            token.usage_limit = usage_limit
            token.expires_at = expires_at
            token.is_active = True
            await session.commit()
            await session.refresh(token)
            return token, created

    async def get_embed_token_by_token(self, token: str) -> Optional[EmbedTokenModel]:
        """Get an embed token by its token string.

        Args:
            token: The token string

        Returns:
            EmbedTokenModel if found, None otherwise
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(EmbedTokenModel).where(
                    EmbedTokenModel.token == token,
                    EmbedTokenModel.organization_id.in_(OrganizationModel.active_ids()),
                )
            )
            return result.scalar_one_or_none()

    async def get_embed_tokens_by_workflow(
        self,
        workflow_id: int,
        organization_id: int,
        active_only: bool = True,
    ) -> List[EmbedTokenModel]:
        """Get website widget tokens for a workflow.

        Args:
            workflow_id: ID of the workflow
            organization_id: ID of the organization
            active_only: If True, only return active tokens

        Returns:
            List of EmbedTokenModel instances
        """
        async with self.async_session() as session:
            query = select(EmbedTokenModel).where(
                and_(
                    EmbedTokenModel.workflow_id == workflow_id,
                    EmbedTokenModel.organization_id == organization_id,
                    EmbedTokenModel.kind == EmbedTokenKind.WIDGET.value,
                )
            )

            if active_only:
                query = query.where(EmbedTokenModel.is_active.is_(True))

            result = await session.execute(
                query.order_by(EmbedTokenModel.created_at.desc())
            )
            return result.scalars().all()

    async def deactivate_workflow_embed_tokens(
        self,
        workflow_id: int,
        organization_id: int,
    ) -> bool:
        """Disable active widget secrets, including duplicates from older deployments."""
        async with self.async_session() as session:
            if not await self._lock_embed_workflow(
                session, workflow_id, organization_id
            ):
                return False
            result = await session.execute(
                update(EmbedTokenModel)
                .where(
                    EmbedTokenModel.workflow_id == workflow_id,
                    EmbedTokenModel.organization_id == organization_id,
                    EmbedTokenModel.kind == EmbedTokenKind.WIDGET.value,
                    EmbedTokenModel.is_active.is_(True),
                )
                .values(is_active=False, updated_at=datetime.now(UTC))
            )
            await session.commit()
            return result.rowcount > 0

    async def reserve_embed_token_usage(
        self, token_id: int, organization_id: int
    ) -> bool:
        """Atomically reserve one use of an organization-scoped embed token.

        Args:
            token_id: ID of the token
            organization_id: Organization that owns the token

        Returns:
            ``True`` when a use was reserved, or ``False`` when the token does
            not exist in the organization or its usage limit is exhausted.
        """
        async with self.async_session() as session:
            reserved = await reserve_embed_use(session, token_id, organization_id)
            await session.commit()
            return reserved

    async def create_embed_session(
        self,
        session_token: str,
        embed_token_id: int,
        workflow_run_id: int,
        client_ip: Optional[str] = None,
        user_agent: Optional[str] = None,
        origin: Optional[str] = None,
        expires_at: Optional[datetime] = None,
    ) -> EmbedSessionModel:
        """Create a new embed session.

        Args:
            session_token: Unique session token
            embed_token_id: ID of the embed token
            workflow_run_id: ID of the workflow run
            client_ip: Client IP address
            user_agent: User agent string
            origin: Origin header
            expires_at: Session expiration time

        Returns:
            Created EmbedSessionModel
        """
        async with self.async_session() as session:
            if expires_at is None:
                expires_at = datetime.now(UTC) + timedelta(hours=1)

            embed_session = EmbedSessionModel(
                session_token=session_token,
                embed_token_id=embed_token_id,
                workflow_run_id=workflow_run_id,
                client_ip=client_ip,
                user_agent=user_agent,
                origin=origin,
                created_at=datetime.now(UTC),
                expires_at=expires_at,
            )

            session.add(embed_session)
            await session.commit()
            await session.refresh(embed_session)

            logger.info(f"Created embed session id={embed_session.id}")
            return embed_session

    async def get_embed_session_by_token(
        self, session_token: str
    ) -> Optional[EmbedSessionModel]:
        """Get an embed session by token (alias for get_embed_session).

        Args:
            session_token: The session token

        Returns:
            EmbedSessionModel if found, None otherwise (doesn't check expiry)
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(EmbedSessionModel)
                .join(
                    EmbedTokenModel,
                    EmbedSessionModel.embed_token_id == EmbedTokenModel.id,
                )
                .where(
                    EmbedSessionModel.session_token == session_token,
                    EmbedTokenModel.organization_id.in_(OrganizationModel.active_ids()),
                )
            )
            return result.scalar_one_or_none()

    async def get_embed_token_by_id(self, token_id: int) -> Optional[EmbedTokenModel]:
        """Get an embed token by ID.

        Args:
            token_id: ID of the token

        Returns:
            EmbedTokenModel if found, None otherwise
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(EmbedTokenModel).where(
                    EmbedTokenModel.id == token_id,
                    EmbedTokenModel.organization_id.in_(OrganizationModel.active_ids()),
                )
            )
            return result.scalar_one_or_none()

    async def get_embed_token_stats(self, token_id: int, organization_id: int) -> dict:
        """Get usage statistics for an embed token.

        Args:
            token_id: ID of the token
            organization_id: ID of the organization

        Returns:
            Dictionary with usage statistics
        """
        from sqlalchemy import func

        async with self.async_session() as session:
            # Get the token
            result = await session.execute(
                select(EmbedTokenModel).where(
                    and_(
                        EmbedTokenModel.id == token_id,
                        EmbedTokenModel.organization_id == organization_id,
                    )
                )
            )
            token = result.scalar_one_or_none()

            if not token:
                return {}

            # Count active sessions using SQL COUNT
            active_sessions_result = await session.execute(
                select(func.count(EmbedSessionModel.id)).where(
                    and_(
                        EmbedSessionModel.embed_token_id == token_id,
                        EmbedSessionModel.expires_at > datetime.now(UTC),
                    )
                )
            )
            active_sessions = active_sessions_result.scalar() or 0

            return {
                "token_id": token_id,
                "usage_count": token.usage_count,
                "usage_limit": token.usage_limit,
                "active_sessions": active_sessions,
                "is_active": token.is_active,
                "created_at": token.created_at.isoformat()
                if token.created_at
                else None,
                "expires_at": token.expires_at.isoformat()
                if token.expires_at
                else None,
                "allowed_domains": token.allowed_domains,
            }

    @staticmethod
    def _share_scope(workflow_id: int, organization_id: int):
        return and_(
            EmbedTokenModel.workflow_id == workflow_id,
            EmbedTokenModel.organization_id == organization_id,
            EmbedTokenModel.kind == EmbedTokenKind.SHARE.value,
        )

    @asynccontextmanager
    async def share_logo_storage_guard(
        self,
        workflow_id: int,
        organization_id: int,
        *,
        delete_if_unused: str | None = None,
    ):
        """Serialize storage changes with links attaching a logo.

        Hold the parent lock through the object operation. Deleted workflows
        allow cleanup only. Disabled links retain their logos for reactivation.
        """
        async with self.async_session() as session:
            exists = await self._lock_embed_workflow(
                session, workflow_id, organization_id
            )
            if delete_if_unused is None:
                yield exists
                return
            linked = await session.scalar(
                select(EmbedTokenModel.id)
                .where(
                    self._share_scope(workflow_id, organization_id),
                    EmbedTokenModel.settings["logo_id"].as_string() == delete_if_unused,
                )
                .limit(1)
            )
            yield linked is None

    async def list_share_links(self, workflow_id: int, organization_id: int):
        # Opening a session isn't a call. Count only runs that started, excluding
        # abandoned reservations whose sessions are removed by voice recovery.
        async with self.async_session() as session:
            result = await session.execute(
                select(EmbedTokenModel, func.count(WorkflowRunModel.id))
                .outerjoin(
                    EmbedSessionModel,
                    EmbedSessionModel.embed_token_id == EmbedTokenModel.id,
                )
                .outerjoin(
                    WorkflowRunModel,
                    and_(
                        WorkflowRunModel.id == EmbedSessionModel.workflow_run_id,
                        WorkflowRunModel.workflow_id == workflow_id,
                        WorkflowRunModel.state != WorkflowRunState.INITIALIZED.value,
                    ),
                )
                .where(self._share_scope(workflow_id, organization_id))
                .group_by(EmbedTokenModel.id)
                .order_by(EmbedTokenModel.id.desc())
            )
            return result.all()

    async def create_share_link(
        self,
        workflow_id: int,
        organization_id: int,
        created_by: int,
        settings: dict,
        *,
        authorize_creation: Callable[[], Awaitable[None]],
    ) -> EmbedTokenModel | None:
        async with self.async_session() as session:
            if not await self._lock_embed_workflow(
                session, workflow_id, organization_id
            ):
                return None
            await authorize_creation()
            link = EmbedTokenModel(
                token=secrets.token_urlsafe(24),
                kind=EmbedTokenKind.SHARE.value,
                workflow_id=workflow_id,
                organization_id=organization_id,
                created_by=created_by,
                settings=settings,
            )
            session.add(link)
            await session.commit()
            await session.refresh(link)
            return link

    async def update_share_link(
        self,
        workflow_id: int,
        organization_id: int,
        link_id: int,
        *,
        settings: dict | None,
        active: bool | None,
        validate_owner: Callable[[EmbedTokenModel], Awaitable[None]],
        validate_logo: Callable[[int, int, str], Awaitable[None]],
    ) -> EmbedTokenModel | None:
        async with self.async_session() as session:
            # Use the same parent-before-link lock order as creation and cleanup.
            if settings and settings.get("logo_id"):
                if not await self._lock_embed_workflow(
                    session, workflow_id, organization_id
                ):
                    return None
                await validate_logo(organization_id, workflow_id, settings["logo_id"])
            link = await session.scalar(
                select(EmbedTokenModel)
                .where(
                    self._share_scope(workflow_id, organization_id),
                    EmbedTokenModel.id == link_id,
                )
                .with_for_update()
            )
            if link is None:
                return None
            if active is True:
                await validate_owner(link)
            if active is not None:
                link.is_active = active
            if settings is not None:
                # Older clients omit the logo. Only explicit null removes it.
                if "logo_id" not in settings and (link.settings or {}).get("logo_id"):
                    settings = {**settings, "logo_id": link.settings["logo_id"]}
                link.settings = settings
            link.updated_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(link)
            return link

    async def delete_share_link(
        self, workflow_id: int, organization_id: int, link_id: int
    ) -> bool:
        async with self.async_session() as session:
            result = await session.execute(
                delete(EmbedTokenModel).where(
                    self._share_scope(workflow_id, organization_id),
                    EmbedTokenModel.id == link_id,
                )
            )
            await session.commit()
            return result.rowcount > 0
