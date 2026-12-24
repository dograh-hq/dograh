"""Database client for managing embed tokens and sessions."""

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import List, Optional

from loguru import logger
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.base_client import BaseDBClient
from api.db.models import (
    EmbedSessionModel,
    EmbedTokenModel,
    OrganizationModel,
    WorkflowModel,
)
from api.enums import EmbedTokenKind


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


@dataclass(frozen=True)
class EmbedTokenPlan:
    """What to publish, decided from the token it replaces."""

    settings: dict
    additional_uses: int
    # Issue a new secret even though the old one is still active.
    replace: bool = False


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

    async def _newest_embed_token(
        self, session: AsyncSession, workflow_id: int, organization_id: int, kind: str
    ) -> EmbedTokenModel | None:
        return await session.scalar(
            select(EmbedTokenModel)
            .where(
                EmbedTokenModel.workflow_id == workflow_id,
                EmbedTokenModel.organization_id == organization_id,
                EmbedTokenModel.kind == kind,
            )
            .order_by(
                EmbedTokenModel.created_at.desc().nulls_last(),
                EmbedTokenModel.id.desc(),
            )
            .limit(1)
        )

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
        additional_uses: Optional[int] = None,
        kind: str = EmbedTokenKind.WIDGET.value,
        plan: Callable[[EmbedTokenModel | None], Awaitable[EmbedTokenPlan | None]]
        | None = None,
    ) -> tuple[EmbedTokenModel, bool | None] | None:
        """Serialize enable, update and owner rotation with deactivation.

        ``additional_uses`` sets the limit relative to the uses already counted.
        ``plan`` decides the settings and uses from the newest token while the
        workflow is locked. When it returns None that token is left as it is,
        and the result says neither created (True) nor updated (False) but None.
        """
        async with self.async_session() as session:
            if not await self._lock_embed_workflow(
                session, workflow_id, organization_id
            ):
                return None
            token = await self._newest_embed_token(
                session, workflow_id, organization_id, kind
            )
            replace = False
            if plan is not None:
                planned = await plan(token)
                if planned is None:
                    return token, None
                settings = planned.settings
                additional_uses = planned.additional_uses
                replace = planned.replace
            if token is not None and replace:
                token.is_active = False
                await session.flush()
            # Never transfer a disabled secret or its sessions to another owner.
            created = (
                token is None
                or replace
                or (not token.is_active and token.created_by != created_by)
            )
            if created:
                await authorize_creation()
                # A card's token is printed in its QR code, so it is kept short
                # (128 bits) to stay easy to scan.
                token = EmbedTokenModel(
                    token=f"card_{secrets.token_urlsafe(16)}"
                    if kind == EmbedTokenKind.CARD.value
                    else f"emb_{secrets.token_urlsafe(32)}",
                    kind=kind,
                    workflow_id=workflow_id,
                    organization_id=organization_id,
                    created_by=created_by,
                )
                session.add(token)
            else:
                token.updated_at = datetime.now(UTC)
            token.allowed_domains = allowed_domains
            token.settings = settings or {}
            if additional_uses is None:
                token.usage_limit = usage_limit
            elif created:
                token.usage_limit = additional_uses
            else:
                # Computed in SQL: a call may be counted while this runs.
                token.usage_limit = EmbedTokenModel.usage_count + additional_uses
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
        kind: str = EmbedTokenKind.WIDGET.value,
    ) -> List[EmbedTokenModel]:
        """Get all embed tokens of one kind for a workflow.

        Args:
            workflow_id: ID of the workflow
            organization_id: ID of the organization
            active_only: If True, only return active tokens
            kind: Which kind of token to return

        Returns:
            List of EmbedTokenModel instances
        """
        async with self.async_session() as session:
            query = select(EmbedTokenModel).where(
                and_(
                    EmbedTokenModel.workflow_id == workflow_id,
                    EmbedTokenModel.organization_id == organization_id,
                    EmbedTokenModel.kind == kind,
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
        kind: str = EmbedTokenKind.WIDGET.value,
    ) -> bool:
        """Disable a kind's active secrets, including duplicates from older deployments."""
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
                    EmbedTokenModel.kind == kind,
                    EmbedTokenModel.is_active.is_(True),
                )
                .values(is_active=False, updated_at=datetime.now(UTC))
            )
            await session.commit()
            return result.rowcount > 0

    async def update_embed_token_settings(
        self,
        workflow_id: int,
        organization_id: int,
        changes: dict,
        *,
        kind: str,
        additional_uses: Optional[int] = None,
    ) -> Optional[EmbedTokenModel]:
        """Merge ``changes`` into the settings of the workflow's newest token.

        ``additional_uses`` also resets how many more uses it allows.
        """
        async with self.async_session() as session:
            if not await self._lock_embed_workflow(
                session, workflow_id, organization_id
            ):
                return None
            token = await self._newest_embed_token(
                session, workflow_id, organization_id, kind
            )
            if token is None:
                return None
            token.settings = {**(token.settings or {}), **changes}
            if additional_uses is not None:
                # Computed in SQL: a call may be counted while this runs.
                token.usage_limit = EmbedTokenModel.usage_count + additional_uses
            token.updated_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(token)
            return token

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
