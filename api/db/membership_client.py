"""Workspace membership, roles, invitations and instance settings."""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional

from sqlalchemy import case, delete, func, literal, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.future import select

from api.db.base_client import BaseDBClient
from api.db.models import (
    APIKeyModel,
    CampaignModel,
    InstanceSettingModel,
    OrganizationInvitationModel,
    OrganizationModel,
    UserModel,
    organization_users_association,
)
from api.db.telephony_phone_number_client import has_open_rentals
from api.utils.api_key import generate_api_key

OWNER_ROLE = "owner"

_members = organization_users_association


def _membership_role_query(user_id: int, organization_id: int):
    return select(_members.c.role).where(
        _members.c.user_id == user_id,
        _members.c.organization_id == organization_id,
        _members.c.organization_id.in_(OrganizationModel.active_ids()),
    )


def _role_after_stack_join(user_id, organization_id, default_role):
    # A Stack write may succeed even if its HTTP response is lost. Until the
    # invitation finishes locally, a login or directory refresh must not grant
    # a higher default role to an invitee whose identity we already verified.
    inv = OrganizationInvitationModel
    reserved = (
        select(
            case(
                (inv.revoked_at.is_(None) & (inv.expires_at > func.now()), inv.role),
                else_="viewer",
            )
        )
        .where(
            inv.accepted_by_user_id == user_id,
            inv.organization_id == organization_id,
            inv.accepted_at.is_(None),
        )
        .order_by(inv.id.desc())
        .limit(1)
        .correlate_except(inv)
        .scalar_subquery()
    )
    # Stack reports team membership, but not which invitation was used. The
    # recipient may have accepted with a secondary email, or joined before
    # the invitation expired or was revoked. Without a verified match, a
    # pending or unresolved delivery must never become an implicit admin grant.
    # Expired and revoked invitations count on purpose, and for as long as
    # they stay unaccepted: the join may predate the expiry or revocation.
    # Such a workspace gives roles by invitation or on the members page.
    unresolved = (
        select(inv.id)
        .where(
            inv.organization_id == organization_id,
            inv.accepted_at.is_(None),
            inv.accepted_by_user_id.is_(None),
        )
        .exists()
    )
    return func.coalesce(reserved, case((unresolved, "viewer"), else_=default_role))


async def _apply_stack_invites(
    session, organization_id: int, verified_users: dict[str, int]
):
    """Honor invitations accepted directly in Stack before assigning default roles.

    Only consider verified primary emails from the current Stack team. An
    acceptance already started through Dograh is handled by _role_after_stack_join.
    """
    if not verified_users:
        return
    inv = OrganizationInvitationModel
    pending = await session.scalars(
        select(inv)
        .where(
            inv.organization_id == organization_id,
            inv.stack_invitation_id.is_not(None),
            inv.accepted_at.is_(None),
            inv.accepted_by_user_id.is_(None),
            inv.revoked_at.is_(None),
            inv.expires_at > func.now(),
            func.lower(inv.email).in_(verified_users),
        )
        .with_for_update()
    )
    for invitation in pending:
        user_id = verified_users[invitation.email.lower()]
        added = await session.execute(
            insert(_members)
            .values(
                user_id=user_id, organization_id=organization_id, role=invitation.role
            )
            .on_conflict_do_nothing()
        )
        if added.rowcount:
            invitation.accepted_at = datetime.now(UTC)
            invitation.accepted_by_user_id = user_id


class LastOwnerError(Exception):
    """The change would leave a workspace without an owner."""


class MembershipNotFoundError(Exception):
    """The user is not a member of the workspace."""


class WorkspaceHasRentalsError(Exception):
    """A workspace must stay accessible until all rentals are released."""


class WorkspaceBusyError(Exception):
    """The workspace still has an active campaign or call."""


class InvitationUnavailableError(Exception):
    """The invitation does not exist, was revoked, was used, or has expired."""


@dataclass(frozen=True)
class OrganizationMember:
    user_id: int
    provider_id: str
    email: str | None
    role: str
    joined_at: datetime | None


@dataclass(frozen=True)
class StackMemberProfile:
    display_name: str | None
    email: str | None
    email_verified: bool


@dataclass(frozen=True)
class UserMembership:
    organization_id: int
    organization_name: str | None
    organization_provider_id: str
    role: str
    deleted_at: datetime | None = None


class MembershipClient(BaseDBClient):
    # ------------------------------------------------------------------
    # Memberships
    # ------------------------------------------------------------------

    async def get_membership_role(
        self, user_id: int, organization_id: int
    ) -> Optional[str]:
        """Return the user's role in the organization, or None if not a member."""
        async with self.async_session() as session:
            result = await session.execute(
                _membership_role_query(user_id, organization_id)
            )
            return result.scalar_one_or_none()

    async def get_session_role(
        self,
        user_id: int,
        organization_id: int,
        *,
        api_key_id: int | None,
        password_version: int,
    ) -> str | None:
        """Recheck an open session against its original workspace in one read.

        A browser follows the user's selected workspace. An API key stays
        bound to its own workspace regardless of its creator's selection.
        """
        query = _membership_role_query(user_id, organization_id)
        if api_key_id is not None:
            credential = select(APIKeyModel.id).where(
                APIKeyModel.id == api_key_id,
                APIKeyModel.created_by == user_id,
                APIKeyModel.organization_id == organization_id,
                APIKeyModel.is_active.is_(True),
                APIKeyModel.archived_at.is_(None),
            )
        else:
            credential = select(UserModel.id).where(
                UserModel.id == user_id,
                UserModel.selected_organization_id == organization_id,
                UserModel.password_version == password_version,
            )
        async with self.async_session() as session:
            return await session.scalar(query.where(credential.exists()))

    async def list_user_memberships(
        self, user_id: int, *, include_deleted: bool = False
    ) -> list[UserMembership]:
        """Active workspaces, plus retained memberships when filtering Stack teams."""
        async with self.async_session() as session:
            query = (
                select(
                    OrganizationModel.id,
                    OrganizationModel.name,
                    OrganizationModel.provider_id,
                    OrganizationModel.deleted_at,
                    _members.c.role,
                )
                .join(_members, _members.c.organization_id == OrganizationModel.id)
                .where(_members.c.user_id == user_id)
                .order_by(OrganizationModel.id)
            )
            if not include_deleted:
                query = query.where(OrganizationModel.deleted_at.is_(None))
            result = await session.execute(query)
            return [
                UserMembership(
                    organization_id=row.id,
                    organization_name=row.name,
                    organization_provider_id=row.provider_id,
                    role=row.role,
                    deleted_at=row.deleted_at,
                )
                for row in result.all()
            ]

    async def list_organization_members(
        self, organization_id: int
    ) -> list[OrganizationMember]:
        async with self.async_session() as session:
            result = await session.execute(
                select(
                    UserModel.id,
                    UserModel.email,
                    UserModel.provider_id,
                    _members.c.role,
                    _members.c.created_at,
                )
                .join(_members, _members.c.user_id == UserModel.id)
                .where(_members.c.organization_id == organization_id)
                .order_by(UserModel.id)
            )
            return [
                OrganizationMember(
                    user_id=row.id,
                    email=row.email,
                    provider_id=row.provider_id,
                    role=row.role,
                    joined_at=row.created_at,
                )
                for row in result.all()
            ]

    async def import_stack_team_members(
        self,
        organization_id: int,
        default_role: str,
        load_directory: Callable[[], Awaitable[dict[str, StackMemberProfile]]],
    ) -> dict[str, StackMemberProfile]:
        """Make previously unseen team members addressable from the Workspace page."""
        async with self.async_session() as session:
            # Serialize a directory snapshot with removals. An older snapshot
            # must never reinsert a membership after a successful removal.
            existing = await self._lock_members(session, organization_id)
            directory = await load_directory()
            if directory:
                await session.execute(
                    insert(UserModel)
                    .values([{"provider_id": key} for key in directory])
                    .on_conflict_do_nothing(index_elements=["provider_id"])
                )
                users = await session.execute(
                    select(UserModel.id, UserModel.provider_id).where(
                        UserModel.provider_id.in_(directory)
                    )
                )
                await _apply_stack_invites(
                    session,
                    organization_id,
                    {
                        profile.email.lower(): user.id
                        for user in users
                        if user.id not in existing
                        and (profile := directory[user.provider_id]).email
                        and profile.email_verified
                    },
                )
                await session.execute(
                    insert(_members)
                    .from_select(
                        ["user_id", "organization_id", "role"],
                        select(
                            UserModel.id,
                            literal(organization_id),
                            _role_after_stack_join(
                                UserModel.id, organization_id, default_role
                            ),
                        ).where(UserModel.provider_id.in_(directory)),
                    )
                    .on_conflict_do_nothing()
                )
            await session.commit()
            return directory

    async def add_organization_member(
        self, user_id: int, organization_id: int, role: str
    ) -> bool:
        """Add a member with a role. Returns False if they were already a member.

        An existing membership keeps its role.
        """
        async with self.async_session() as session:
            stmt = (
                insert(_members)
                .values(user_id=user_id, organization_id=organization_id, role=role)
                .on_conflict_do_nothing()
            )
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount > 0

    async def join_organization(
        self,
        user_id: int,
        organization_id: int,
        *,
        default_role: str,
        verified_email: str | None = None,
    ) -> str:
        """Make sure the user is a member and return their role.

        Used when the auth provider, not Dograh, decides who is on the team.
        The first member of an organization becomes its owner. Later members
        get their invitation role, or the workspace default when there are no
        unresolved invitations. Decide this inside the INSERT so a burst of
        first requests cannot leave a new organization without an owner.
        """
        async with self.async_session() as session:
            # Serialise joins to one organization: two first requests would
            # otherwise both see no members and both become owner.
            await session.execute(
                select(OrganizationModel.id)
                .where(OrganizationModel.id == organization_id)
                .with_for_update()
            )
            if verified_email:
                await _apply_stack_invites(
                    session, organization_id, {verified_email.lower(): user_id}
                )
            has_members = (
                select(_members.c.user_id)
                .where(_members.c.organization_id == organization_id)
                .exists()
            )
            role_for_new_member = case(
                (
                    has_members,
                    _role_after_stack_join(user_id, organization_id, default_role),
                ),
                else_=literal(OWNER_ROLE),
            )
            await session.execute(
                insert(_members)
                .from_select(
                    ["user_id", "organization_id", "role"],
                    select(
                        literal(user_id), literal(organization_id), role_for_new_member
                    ),
                )
                .on_conflict_do_nothing()
            )
            await session.commit()
            result = await session.execute(
                select(_members.c.role).where(
                    (_members.c.user_id == user_id)
                    & (_members.c.organization_id == organization_id)
                )
            )
            return result.scalar_one()

    async def _lock_members(self, session, organization_id: int) -> dict[int, str]:
        """Lock every membership row of a workspace and return {user_id: role}.

        Role changes and removals take this lock so two concurrent requests
        cannot each remove "the other" last owner.
        """
        result = await session.execute(
            select(_members.c.user_id, _members.c.role)
            .where(_members.c.organization_id == organization_id)
            .with_for_update()
        )
        return {row.user_id: row.role for row in result.all()}

    async def set_member_role(
        self, organization_id: int, user_id: int, role: str
    ) -> str:
        """Change a member's role. Returns the previous role.

        Raises MembershipNotFoundError, or LastOwnerError when it would demote
        the only owner.
        """
        async with self.async_session() as session:
            roles = await self._lock_members(session, organization_id)
            if user_id not in roles:
                raise MembershipNotFoundError()
            previous = roles[user_id]
            if previous == OWNER_ROLE and role != OWNER_ROLE:
                owners = sum(1 for r in roles.values() if r == OWNER_ROLE)
                if owners <= 1:
                    raise LastOwnerError()
            await session.execute(
                update(_members)
                .where(
                    (_members.c.organization_id == organization_id)
                    & (_members.c.user_id == user_id)
                )
                .values(role=role)
            )
            await session.commit()
            return previous

    async def remove_organization_member(
        self,
        organization_id: int,
        user_id: int,
        *,
        before_commit: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        """Remove a member. Returns the role they had.

        If the workspace was the user's selected one, their selection moves to
        another workspace they belong to, or is cleared. Raises
        MembershipNotFoundError, or LastOwnerError for the only owner.
        """
        async with self.async_session() as session:
            roles = await self._lock_members(session, organization_id)
            if user_id not in roles:
                raise MembershipNotFoundError()
            previous = roles[user_id]
            if previous == OWNER_ROLE:
                owners = sum(1 for r in roles.values() if r == OWNER_ROLE)
                if owners <= 1:
                    raise LastOwnerError()
            await session.execute(
                delete(_members).where(
                    (_members.c.organization_id == organization_id)
                    & (_members.c.user_id == user_id)
                )
            )
            fallback = await session.execute(
                select(func.min(_members.c.organization_id)).where(
                    _members.c.user_id == user_id,
                    _members.c.organization_id.in_(OrganizationModel.active_ids()),
                )
            )
            await session.execute(
                update(UserModel)
                .where(
                    (UserModel.id == user_id)
                    & (UserModel.selected_organization_id == organization_id)
                )
                .values(selected_organization_id=fallback.scalar_one_or_none())
            )
            if before_commit:
                await before_commit()
            await session.commit()
            return previous

    # ------------------------------------------------------------------
    # Organizations
    # ------------------------------------------------------------------

    async def mark_workspace_deleted(
        self,
        organization_id: int,
        actor_user_id: int,
        *,
        validate: Callable[[str, str | None], None],
        check_calls: Callable[[], Awaitable[None]],
    ) -> None:
        """Hide a workspace without removing any of its data or memberships."""
        async with self.async_session() as session:
            # Recheck the selection, role and name under lock. Another tab can
            # switch workspaces or another owner can revoke access at any time.
            workspace = (
                await session.execute(
                    select(OrganizationModel.name, _members.c.role)
                    .select_from(OrganizationModel)
                    .join(_members, _members.c.organization_id == OrganizationModel.id)
                    .join(UserModel, UserModel.id == _members.c.user_id)
                    .where(
                        OrganizationModel.id == organization_id,
                        OrganizationModel.deleted_at.is_(None),
                        UserModel.id == actor_user_id,
                        UserModel.selected_organization_id == organization_id,
                    )
                    .with_for_update()
                )
            ).one_or_none()
            if workspace is None:
                raise MembershipNotFoundError()
            validate(workspace.role, workspace.name)
            if await session.scalar(select(has_open_rentals(organization_id))):
                raise WorkspaceHasRentalsError()

            campaigns = await session.scalars(
                select(CampaignModel.state)
                .where(CampaignModel.organization_id == organization_id)
                .with_for_update()
            )
            if any(state in ("syncing", "running") for state in campaigns):
                raise WorkspaceBusyError()

            await check_calls()
            await session.execute(
                update(OrganizationModel)
                .where(OrganizationModel.id == organization_id)
                .values(deleted_at=func.now())
            )
            # Only move people who had this workspace selected. Keep the
            # membership rows so a retained Stack team stays hidden for them.
            fallback = (
                select(func.min(_members.c.organization_id))
                .where(
                    _members.c.user_id == UserModel.id,
                    _members.c.organization_id.in_(OrganizationModel.active_ids()),
                )
                .correlate(UserModel)
                .scalar_subquery()
            )
            await session.execute(
                update(UserModel)
                .where(UserModel.selected_organization_id == organization_id)
                .values(selected_organization_id=fallback)
            )
            await session.commit()

    async def update_organization_profile(
        self,
        organization_id: int,
        *,
        name: str | None = None,
        default_member_role: str | None = None,
    ) -> Optional[OrganizationModel]:
        """Update the given profile fields; fields left as None are unchanged."""
        values: dict[str, Any] = {}
        if name is not None:
            values["name"] = name
        if default_member_role is not None:
            values["default_member_role"] = default_member_role
        async with self.async_session() as session:
            if values:
                await session.execute(
                    update(OrganizationModel)
                    .where(OrganizationModel.id == organization_id)
                    .values(**values)
                )
                await session.commit()
            result = await session.execute(
                select(OrganizationModel).where(OrganizationModel.id == organization_id)
            )
            return result.scalars().first()

    async def set_organization_name_if_changed(
        self, organization_id: int, name: str
    ) -> None:
        """Mirror a name owned elsewhere (the Stack team name) onto the org."""
        async with self.async_session() as session:
            await session.execute(
                update(OrganizationModel)
                .where(
                    (OrganizationModel.id == organization_id)
                    & (OrganizationModel.name.is_distinct_from(name))
                )
                .values(name=name)
            )
            await session.commit()

    async def create_organization_with_owner(
        self, *, name: str, owner_user_id: int
    ) -> OrganizationModel:
        """Create a workspace owned by ``owner_user_id`` with a default API key.

        Used for workspaces created inside Dograh (local auth). Does not change
        the owner's selected workspace.
        """
        async with self.async_session() as session:
            organization = OrganizationModel(
                provider_id=f"org_oss_{uuid.uuid4()}",
                name=name,
                # A workspace someone builds deliberately should not hand out
                # admin by default the way legacy mirrored teams do.
                default_member_role="viewer",
            )
            session.add(organization)
            await session.flush()
            await session.execute(
                insert(_members).values(
                    user_id=owner_user_id,
                    organization_id=organization.id,
                    role=OWNER_ROLE,
                )
            )
            _, key_hash, key_prefix = generate_api_key()
            session.add(
                APIKeyModel(
                    organization_id=organization.id,
                    name="Default API Key",
                    key_hash=key_hash,
                    key_prefix=key_prefix,
                    is_active=True,
                    created_by=owner_user_id,
                )
            )
            await session.commit()
            await session.refresh(organization)
            return organization

    # ------------------------------------------------------------------
    # Invitations
    # ------------------------------------------------------------------

    async def create_organization_invitation(
        self,
        *,
        organization_id: int,
        email: str,
        role: str,
        token_hash: str,
        invited_by_user_id: int,
        expires_at: datetime,
        send_invitation: Callable[[str | None], Awaitable[str]] | None = None,
    ) -> OrganizationInvitationModel:
        """Create an invitation, replacing any open one for the same email."""
        normalized = email.strip().lower()
        invitation = OrganizationInvitationModel(
            organization_id=organization_id,
            email=normalized,
            role=role,
            token_hash=token_hash,
            invited_by_user_id=invited_by_user_id,
            expires_at=expires_at,
        )
        async with self.async_session() as session:
            if send_invitation:
                # Stack can deliver the email even if its response is lost or
                # this process dies. Commit a closed invitation first so a
                # concurrent login can never fall back to a privileged role.
                # It cannot be listed or redeemed, and does not displace the
                # previous open invitation until the send succeeds.
                invitation.revoked_at = datetime.now(UTC)
                session.add(invitation)
                await session.flush()
                session.expunge(invitation)
                await session.commit()
                invitation.revoked_at = None

            replaced = await session.execute(
                update(OrganizationInvitationModel)
                .where(
                    (OrganizationInvitationModel.organization_id == organization_id)
                    & (func.lower(OrganizationInvitationModel.email) == normalized)
                    & OrganizationInvitationModel.accepted_at.is_(None)
                    & OrganizationInvitationModel.revoked_at.is_(None)
                )
                .values(revoked_at=datetime.now(UTC))
                .returning(
                    case(
                        (
                            OrganizationInvitationModel.expires_at > func.now(),
                            OrganizationInvitationModel.stack_invitation_id,
                        )
                    )
                )
            )
            previous_stack_id = replaced.scalar_one_or_none()
            session.add(invitation)
            if send_invitation:
                # Claim the unique pending slot before sending. A refused send
                # rolls back the previous invite's revocation and leaves the
                # new row as it was committed above: closed, so it is never
                # listed or redeemed.
                await session.flush()
                invitation.stack_invitation_id = await send_invitation(
                    previous_stack_id
                )
            # Return the inserted values without a second transaction. If
            # refreshing after commit failed, the caller could retract a
            # successfully committed Stack invitation.
            await session.flush()
            session.expunge(invitation)
            await session.commit()
            return invitation

    async def list_pending_organization_invitations(
        self, organization_id: int
    ) -> list[OrganizationInvitationModel]:
        async with self.async_session() as session:
            result = await session.execute(
                select(OrganizationInvitationModel)
                .where(
                    (OrganizationInvitationModel.organization_id == organization_id)
                    & OrganizationInvitationModel.accepted_at.is_(None)
                    & OrganizationInvitationModel.revoked_at.is_(None)
                    & (OrganizationInvitationModel.expires_at > datetime.now(UTC))
                )
                .order_by(OrganizationInvitationModel.created_at.desc())
            )
            return list(result.scalars().all())

    async def revoke_organization_invitation(
        self,
        organization_id: int,
        invitation_id: int,
        *,
        revoke_stack: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        async with self.async_session() as session:
            result = await session.execute(
                update(OrganizationInvitationModel)
                .where(
                    (OrganizationInvitationModel.id == invitation_id)
                    & (OrganizationInvitationModel.organization_id == organization_id)
                    & OrganizationInvitationModel.accepted_at.is_(None)
                    & OrganizationInvitationModel.revoked_at.is_(None)
                )
                .values(revoked_at=datetime.now(UTC))
                .returning(OrganizationInvitationModel.stack_invitation_id)
            )
            revoked = result.one_or_none()
            if revoked is None:
                return False
            if revoked.stack_invitation_id and revoke_stack:
                await revoke_stack(revoked.stack_invitation_id)
            await session.commit()
            return True

    async def get_open_invitation_by_token_hash(
        self, token_hash: str
    ) -> Optional[OrganizationInvitationModel]:
        """Return the invitation if it can still be accepted, else None."""
        async with self.async_session() as session:
            result = await session.execute(
                select(OrganizationInvitationModel).where(
                    (OrganizationInvitationModel.token_hash == token_hash)
                    & OrganizationInvitationModel.organization_id.in_(
                        OrganizationModel.active_ids()
                    )
                    & OrganizationInvitationModel.accepted_at.is_(None)
                    & OrganizationInvitationModel.revoked_at.is_(None)
                    & (OrganizationInvitationModel.expires_at > datetime.now(UTC))
                )
            )
            return result.scalars().first()

    async def reserve_stack_invitee(self, invitation_id: int, user_id: int) -> bool:
        inv = OrganizationInvitationModel
        async with self.async_session() as session:
            result = await session.execute(
                update(inv)
                .where(
                    inv.id == invitation_id,
                    inv.revoked_at.is_(None),
                    inv.accepted_at.is_(None),
                    inv.expires_at > func.now(),
                    inv.accepted_by_user_id.is_(None)
                    | (inv.accepted_by_user_id == user_id),
                )
                .values(accepted_by_user_id=user_id)
            )
            await session.commit()
            return result.rowcount == 1

    async def accept_organization_invitation(
        self,
        token_hash: str,
        user_id: int,
        *,
        before_commit: Callable[[], Awaitable[None]] | None = None,
    ) -> OrganizationInvitationModel:
        """Consume an invitation: add the membership and select the workspace.

        Atomic, so an invitation can be used exactly once. Someone who is
        already a member keeps their current role. Raises
        InvitationUnavailableError if the invitation can no longer be used.
        """
        async with self.async_session() as session:
            now = datetime.now(UTC)
            claimed = await session.execute(
                update(OrganizationInvitationModel)
                .where(
                    (OrganizationInvitationModel.token_hash == token_hash)
                    & OrganizationInvitationModel.organization_id.in_(
                        OrganizationModel.active_ids()
                    )
                    & OrganizationInvitationModel.accepted_at.is_(None)
                    & OrganizationInvitationModel.revoked_at.is_(None)
                    & (OrganizationInvitationModel.expires_at > now)
                    # Reserved for someone else while their acceptance is in
                    # flight: the link alone must not let another user take it.
                    & (
                        OrganizationInvitationModel.accepted_by_user_id.is_(None)
                        | (OrganizationInvitationModel.accepted_by_user_id == user_id)
                    )
                )
                .values(accepted_at=now, accepted_by_user_id=user_id)
                .returning(OrganizationInvitationModel.id)
            )
            invitation_id = claimed.scalar_one_or_none()
            if invitation_id is None:
                raise InvitationUnavailableError()
            invitation = await session.get(OrganizationInvitationModel, invitation_id)
            await session.execute(
                insert(_members)
                .values(
                    user_id=user_id,
                    organization_id=invitation.organization_id,
                    role=invitation.role,
                )
                .on_conflict_do_nothing()
            )
            await session.execute(
                update(UserModel)
                .where(UserModel.id == user_id)
                .values(selected_organization_id=invitation.organization_id)
            )
            if before_commit:
                await before_commit()
            await session.commit()
            await session.refresh(invitation)
            return invitation

    async def get_first_user_id(self) -> int | None:
        """Id of the first account created on this installation."""
        async with self.async_session() as session:
            result = await session.execute(select(func.min(UserModel.id)))
            return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # Instance settings
    # ------------------------------------------------------------------

    async def get_instance_setting(self, key: str) -> Any | None:
        async with self.async_session() as session:
            result = await session.execute(
                select(InstanceSettingModel.value).where(
                    InstanceSettingModel.key == key
                )
            )
            return result.scalar_one_or_none()

    async def set_instance_setting(self, key: str, value: Any) -> None:
        async with self.async_session() as session:
            stmt = insert(InstanceSettingModel).values(
                key=key, value=value, updated_at=datetime.now(UTC)
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value": value, "updated_at": datetime.now(UTC)},
            )
            await session.execute(stmt)
            await session.commit()

    async def delete_instance_setting(self, key: str) -> None:
        async with self.async_session() as session:
            await session.execute(
                delete(InstanceSettingModel).where(InstanceSettingModel.key == key)
            )
            await session.commit()
