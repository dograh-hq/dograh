"""Workspace membership operations shared by both auth providers.

Who may be *added* to a workspace is an enterprise concern and lives in
``api.ee``. Everything here must keep working without a licence: seeing who
is in a workspace, switching between workspaces you already belong to, and,
because it is a security control, removing people.
"""

import asyncio

from fastapi import HTTPException
from loguru import logger
from redis.exceptions import RedisError

from api.constants import AUTH_PROVIDER, DEPLOYMENT_MODE
from api.db import db_client
from api.db.membership_client import (
    LastOwnerError,
    MembershipNotFoundError,
    StackMemberProfile,
    WorkspaceBusyError,
    WorkspaceHasRentalsError,
)
from api.db.models import UserModel
from api.schemas.membership import (
    AccessContextResponse,
    LicenseSummary,
    MemberResponse,
    RoleInfo,
    WorkspaceProfileResponse,
    WorkspaceSummary,
)
from api.services.auth.depends import ORGANIZATION_ROLE_ATTR, workspace_session
from api.services.auth.stack_auth import stackauth
from api.services.authz.context import AuthContext, ensure_permission, permission_denied
from api.services.authz.permissions import (
    ROLE_DESCRIPTIONS,
    ROLE_ORDER,
    ROLE_PERMISSIONS,
    Perm,
    Role,
    can_grant_role,
    parse_role,
    permissions_for_role,
)
from api.services.call_concurrency import call_concurrency
from api.services.entitlements import (
    ERROR_CODE_HEADER,
    Feature,
    LicenseState,
    enabled_features,
    license_status,
    require_feature,
)
from api.services.membership.naming import (
    clean_workspace_name,
    display_workspace_name,
)

LAST_OWNER_MESSAGE = (
    "A workspace needs at least one owner. Make someone else an owner first."
)


def audit(
    event: str, *, actor_user_id: int | None, organization_id: int, **details
) -> None:
    """Record a membership change.

    One structured log line per change today; the audit log will be built on
    the same events.
    """
    logger.bind(
        audit_event=event,
        actor_user_id=actor_user_id,
        organization_id=organization_id,
        **details,
    ).info(
        f"audit {event} org={organization_id} actor={actor_user_id} "
        + " ".join(f"{key}={value}" for key, value in details.items())
    )


def manages_membership() -> bool:
    """Whether Dograh, rather than the auth provider, owns team membership."""
    return AUTH_PROVIDER == "local"


def require_dograh_managed_membership() -> None:
    if not manages_membership():
        raise HTTPException(
            status_code=409,
            detail=("Use the workspace switcher to select your Stack team."),
            headers={ERROR_CODE_HEADER: "membership_managed_by_provider"},
        )


def stack_session(user: UserModel) -> str:
    session = workspace_session.get()
    if not session or session.provider_id != user.provider_id:
        raise HTTPException(
            status_code=403, detail="Sign in with Stack to manage this workspace."
        )
    return session.access_token


async def _stack_removal(context: AuthContext, target_user_id: int):
    if manages_membership():
        return None
    token = stack_session(context.user)
    org = await db_client.get_organization_by_id(context.organization_id)

    target = "me"
    if target_user_id != context.user.id:
        member = await db_client.get_user_by_id(target_user_id)
        if member is None:
            raise HTTPException(status_code=404, detail="Member not found")
        target = member.provider_id

    async def remove_from_stack():
        await stackauth.workspace_request(
            "DELETE",
            f"/team-memberships/{org.provider_id}/{target}",
            {},
            token=token,
            already_done="TEAM_MEMBERSHIP_NOT_FOUND",
        )

    return remove_from_stack


def parse_assignable_role(value: str) -> Role:
    role = parse_role(value)
    if role is None:
        raise HTTPException(status_code=422, detail=f"Unknown role: {value}")
    return role


def ensure_can_grant(context: AuthContext, role: Role) -> None:
    """Nobody may hand out, or take away, a role above their own."""
    if not can_grant_role(context.permissions, role):
        raise HTTPException(
            status_code=403,
            detail=f"Your role does not allow managing the {role.value} role.",
            headers={ERROR_CODE_HEADER: "permission_denied"},
        )


def list_roles(context: AuthContext) -> list[RoleInfo]:
    return [
        RoleInfo(
            role=role.value,
            description=ROLE_DESCRIPTIONS[role],
            permissions=sorted(p.value for p in ROLE_PERMISSIONS[role]),
            assignable=can_grant_role(context.permissions, role),
        )
        for role in ROLE_ORDER
    ]


async def get_access_context(user: UserModel) -> AccessContextResponse:
    """Describe the user's workspaces, role and what is switched on.

    Works for a user who belongs to no workspace, so the UI can tell them so.
    """
    memberships = await db_client.list_user_memberships(
        user.id, include_deleted=not manages_membership()
    )
    deleted_team_ids = {
        m.organization_provider_id for m in memberships if m.deleted_at is not None
    }
    session = workspace_session.get()
    if session and session.provider_id == user.provider_id and session.deleted_team_id:
        deleted_team_ids.add(session.deleted_team_id)
    workspaces = [
        WorkspaceSummary(
            id=m.organization_id,
            stack_team_id=None if manages_membership() else m.organization_provider_id,
            name=display_workspace_name(m.organization_name, m.organization_id),
            role=m.role,
        )
        for m in memberships
        if m.deleted_at is None
    ]
    organization_id = user.selected_organization_id
    current = next((w for w in workspaces if w.id == organization_id), None)
    # Trust the role authentication resolved over the list above: they are read
    # a moment apart, and the authenticated one is what the API will enforce.
    role = getattr(user, ORGANIZATION_ROLE_ATTR, None)
    if current is not None and role is not None:
        current = current.model_copy(update={"role": role})

    status = await license_status()
    return AccessContextResponse(
        user_id=user.id,
        email=user.email,
        auth_provider=AUTH_PROVIDER,
        deployment_mode=DEPLOYMENT_MODE,
        workspace=current,
        permissions=sorted(
            p.value for p in permissions_for_role(current.role if current else None)
        ),
        workspaces=workspaces,
        deleted_stack_team_ids=sorted(deleted_team_ids),
        features=sorted(f.value for f in await enabled_features(organization_id)),
        manages_membership=manages_membership(),
        license=(
            None
            if status.state is LicenseState.NONE
            else LicenseSummary(
                state=status.state.value,
                expires_at=status.expires_at,
                grace_ends_at=status.grace_ends_at,
            )
        ),
    )


async def list_members(context: AuthContext) -> list[MemberResponse]:
    directory = None
    if not manages_membership() and workspace_session.get():
        token = stack_session(context.user)
        org = await db_client.get_organization_by_id(context.organization_id)

        async def load_directory():
            response = await stackauth.workspace_request(
                "GET",
                f"/team-member-profiles?team_id={org.provider_id}",
                None,
                token=token,
            )
            visible = {
                p["user_id"]: p.get("display_name")
                for p in response["items"]
                if p["team_id"] == org.provider_id
            }
            if not visible:
                return {}
            # Client profiles define which members the caller can see. Only server
            # profiles include the user's primary email and verification status.
            profiles = await stackauth.workspace_request(
                "GET",
                f"/team-member-profiles?team_id={org.provider_id}",
                None,
                token=None,
            )
            users = {
                profile["user_id"]: profile["user"]
                for profile in profiles["items"]
                if profile["team_id"] == org.provider_id
                and profile["user_id"] in visible
            }
            return {
                provider_id: StackMemberProfile(
                    display_name=name,
                    email=users.get(provider_id, {}).get("primary_email"),
                    email_verified=users.get(provider_id, {}).get(
                        "primary_email_verified"
                    )
                    is True,
                )
                for provider_id, name in visible.items()
            }

        directory = await db_client.import_stack_team_members(
            org.id, org.default_member_role, load_directory
        )
    members = await db_client.list_organization_members(context.organization_id)
    return [
        MemberResponse(
            user_id=m.user_id,
            email=directory[m.provider_id].email if directory else m.email,
            display_name=directory[m.provider_id].display_name if directory else None,
            role=m.role,
            joined_at=m.joined_at,
            is_you=m.user_id == context.user.id,
        )
        for m in members
        if directory is None or m.provider_id in directory
    ]


async def switch_workspace(user: UserModel, organization_id: int) -> WorkspaceSummary:
    """Select another workspace the user already belongs to."""
    require_dograh_managed_membership()
    role = await db_client.get_membership_role(user.id, organization_id)
    organization = (
        await db_client.get_organization_by_id(organization_id) if role else None
    )
    if role is None or organization is None:
        # Same answer whether the workspace does not exist or is not theirs.
        raise HTTPException(status_code=404, detail="Workspace not found")
    await db_client.update_user_selected_organization(user.id, organization_id)
    return WorkspaceSummary(
        id=organization.id,
        name=display_workspace_name(organization.name, organization.id),
        role=role,
    )


async def remove_member(context: AuthContext, target_user_id: int) -> None:
    if target_user_id == context.user.id:
        raise HTTPException(
            status_code=400, detail="Use 'Leave workspace' to remove yourself."
        )
    target_role = await db_client.get_membership_role(
        target_user_id, context.organization_id
    )
    if target_role is None:
        raise HTTPException(status_code=404, detail="Member not found")
    # An unknown stored role grants nothing, so anyone who manages members may
    # remove its holder.
    parsed = parse_role(target_role)
    if parsed is not None:
        ensure_can_grant(context, parsed)
    try:
        await db_client.remove_organization_member(
            context.organization_id,
            target_user_id,
            before_commit=await _stack_removal(context, target_user_id),
        )
    except MembershipNotFoundError:
        raise HTTPException(status_code=404, detail="Member not found")
    except LastOwnerError:
        raise HTTPException(status_code=409, detail=LAST_OWNER_MESSAGE)
    audit(
        "member_removed",
        actor_user_id=context.user.id,
        organization_id=context.organization_id,
        target_user_id=target_user_id,
        previous_role=target_role,
    )


async def leave_workspace(context: AuthContext) -> None:
    try:
        await db_client.remove_organization_member(
            context.organization_id,
            context.user.id,
            before_commit=await _stack_removal(context, context.user.id),
        )
    except MembershipNotFoundError:
        raise HTTPException(status_code=404, detail="Member not found")
    except LastOwnerError:
        raise HTTPException(status_code=409, detail=LAST_OWNER_MESSAGE)
    audit(
        "member_left",
        actor_user_id=context.user.id,
        organization_id=context.organization_id,
        previous_role=context.role,
    )


async def delete_workspace(
    context: AuthContext, organization_id: int, confirmation_name: str
) -> None:
    ensure_permission(context, Perm.ORG_OWNERSHIP)
    if organization_id != context.organization_id:
        raise HTTPException(
            status_code=409,
            detail="Your selected workspace changed. Reload and try again.",
        )
    token = None if manages_membership() else stack_session(context.user)

    def validate(role: str, name: str | None) -> None:
        if Perm.ORG_OWNERSHIP not in permissions_for_role(role):
            raise permission_denied(Perm.ORG_OWNERSHIP)
        if confirmation_name != display_workspace_name(name, organization_id):
            raise HTTPException(
                status_code=409,
                detail="The confirmation does not match the current workspace name.",
            )

    async def check_calls() -> None:
        # Include reserved call slots from every worker, even before a run starts.
        try:
            async with asyncio.timeout(5):
                active = await call_concurrency.get_org_active_calls(organization_id)
        except (RedisError, OSError) as exc:
            raise HTTPException(
                status_code=503, detail="Could not check for active calls. Try again."
            ) from exc
        if active:
            raise WorkspaceBusyError()

    try:
        await db_client.mark_workspace_deleted(
            organization_id, context.user.id, validate=validate, check_calls=check_calls
        )
    except MembershipNotFoundError:
        raise HTTPException(status_code=404, detail="Workspace not found")
    except WorkspaceHasRentalsError:
        raise HTTPException(
            status_code=409,
            detail="Finish pending purchases and release rented phone numbers before deleting this workspace.",
        )
    except WorkspaceBusyError:
        raise HTTPException(
            status_code=409,
            detail="Wait for calls to finish and pause any running campaigns before deleting this workspace.",
        )

    audit(
        "workspace_deleted",
        actor_user_id=context.user.id,
        organization_id=organization_id,
    )
    # The Stack team remains intact. A stale selection cannot reopen it,
    # even if the SDK fails to switch to a remaining team.
    if token is not None:
        try:
            remaining = await db_client.list_user_memberships(context.user.id)
            await stackauth.workspace_request(
                "PATCH",
                "/users/me",
                {
                    "selected_team_id": remaining[0].organization_provider_id
                    if remaining
                    else None
                },
                token=token,
            )
        except Exception:  # noqa: BLE001 - the deletion has already committed
            logger.exception(
                "Failed to select a team after deleting workspace {}", organization_id
            )


async def get_workspace_profile(context: AuthContext) -> WorkspaceProfileResponse:
    organization = await db_client.get_organization_by_id(context.organization_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return _profile(organization)


async def update_workspace_profile(
    context: AuthContext, *, name: str | None, default_member_role: str | None
) -> WorkspaceProfileResponse:
    cleaned_name = None
    if name is not None:
        try:
            cleaned_name = clean_workspace_name(name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    if default_member_role is not None:
        await require_feature(context.organization_id, Feature.ROLE_ASSIGNMENT)
        role = parse_assignable_role(default_member_role)
        if Perm.ORG_OWNERSHIP in permissions_for_role(role):
            # Everyone who joins later would own the workspace.
            raise HTTPException(
                status_code=422, detail="Owner cannot be the default member role."
            )
        ensure_can_grant(context, role)
        if not context.has(Perm.MEMBERS_MANAGE):
            raise HTTPException(
                status_code=403,
                detail="Your role does not allow changing the default member role.",
                headers={ERROR_CODE_HEADER: "permission_denied"},
            )
    if cleaned_name and not manages_membership():
        org = await db_client.get_organization_by_id(context.organization_id)
        await stackauth.workspace_request(
            "PATCH",
            f"/teams/{org.provider_id}",
            {"display_name": cleaned_name},
            token=stack_session(context.user),
        )
    organization = await db_client.update_organization_profile(
        context.organization_id,
        name=cleaned_name,
        default_member_role=default_member_role,
    )
    if organization is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    audit(
        "workspace_updated",
        actor_user_id=context.user.id,
        organization_id=context.organization_id,
        name=cleaned_name,
        default_member_role=default_member_role,
    )
    return _profile(organization)


def _profile(organization) -> WorkspaceProfileResponse:
    return WorkspaceProfileResponse(
        id=organization.id,
        name=display_workspace_name(organization.name, organization.id),
        default_member_role=organization.default_member_role,
    )
