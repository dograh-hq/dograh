"""Who is making this request, in which workspace, and what they may do.

Authentication (``api.services.auth.depends.get_user``) answers "who is this
and which workspace did they pick" and differs per auth provider. Everything
here is shared: it turns that answer into a role and a set of permissions
using the membership stored in Dograh's database.

Routes declare what they need::

    @router.post("/workflow/{workflow_id}/publish")
    async def publish(user: UserModel = Depends(require(Perm.WORKFLOWS_PUBLISH))):

``require()`` with no permissions means "any member of the selected
workspace". ``api/tests/test_route_permissions.py`` fails if an authenticated
route declares neither ``require()`` nor an explicit exemption.
"""

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Callable

from fastapi import Depends, HTTPException, WebSocket

from api.db import db_client
from api.db.models import UserModel
from api.services.account_policy import require_creator
from api.services.auth.depends import ORGANIZATION_ROLE_ATTR, get_user, get_user_ws
from api.services.authz.permissions import Perm, permissions_for_role
from api.services.entitlements import ERROR_CODE_HEADER

# Attribute set on the dependency ``require()`` returns, read by the route
# coverage test and by the route inventory.
REQUIRED_PERMISSIONS_ATTR = "__dograh_required_permissions__"


@dataclass(frozen=True)
class AuthContext:
    user: UserModel
    organization_id: int
    role: str
    permissions: frozenset[Perm]

    def has(self, *permissions: Perm) -> bool:
        return all(permission in self.permissions for permission in permissions)

    @property
    def can_read_call_content(self) -> bool:
        return Perm.CALLS_CONTENT_READ in self.permissions


def permission_denied(permission: Perm) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail=(
            "Your role in this workspace does not allow this "
            f"(requires {permission.value})."
        ),
        headers={ERROR_CODE_HEADER: "permission_denied"},
    )


_UNSET = object()


async def _stored_role(user: UserModel, organization_id: int) -> str | None:
    """The role in the membership table, for a user object that carries none."""
    return await db_client.get_membership_role(user.id, organization_id)


async def resolve_auth_context(user: UserModel) -> AuthContext:
    """Build the AuthContext for an authenticated user.

    ``get_user`` leaves the role on the user object (None when they have no
    membership). The database lookup is a fallback for user objects that did
    not come through it and so carry no role at all.
    """
    organization_id = getattr(user, "selected_organization_id", None)
    if not organization_id:
        # Status and wording predate workspaces and are part of the API
        # contract; the header lets the UI tell this apart from other 400s.
        raise HTTPException(
            status_code=400,
            detail="No organization selected",
            headers={ERROR_CODE_HEADER: "no_workspace"},
        )
    role = getattr(user, ORGANIZATION_ROLE_ATTR, _UNSET)
    if role is not None and not isinstance(role, str):
        # Not something authentication put there (a role is always a string).
        role = await _stored_role(user, organization_id)
    if role is None:
        raise HTTPException(
            status_code=403,
            detail="You are not a member of this workspace.",
            headers={ERROR_CODE_HEADER: "not_a_member"},
        )
    return AuthContext(
        user=user,
        organization_id=organization_id,
        role=role,
        permissions=permissions_for_role(role),
    )


async def get_auth_context(user: UserModel = Depends(get_user)) -> AuthContext:
    return await resolve_auth_context(user)


def require(*permissions: Perm) -> Callable[..., UserModel]:
    """Dependency: the caller is a member of their selected workspace and holds
    every permission listed. Returns the user, so it drops in for ``get_user``.
    """

    async def dependency(
        context: AuthContext = Depends(get_auth_context),
    ) -> UserModel:
        for permission in permissions:
            if permission not in context.permissions:
                raise permission_denied(permission)
        return context.user

    setattr(dependency, REQUIRED_PERMISSIONS_ATTR, tuple(permissions))
    return dependency


def require_ws(*permissions: Perm) -> Callable[..., UserModel]:
    """``require`` for WebSocket routes: closes the socket when access is denied."""

    async def dependency(
        websocket: WebSocket, user: UserModel = Depends(get_user_ws)
    ) -> UserModel:
        try:
            context = await resolve_auth_context(user)
            for permission in permissions:
                ensure_permission(context, permission)
        except HTTPException as exc:
            await websocket.close(code=1008, reason=str(exc.detail))
            raise
        return user

    setattr(dependency, REQUIRED_PERMISSIONS_ATTR, tuple(permissions))
    return dependency


async def ensure_api_key_permission(api_key, permission: Perm) -> UserModel | None:
    """Check an API key used outside ``get_user`` (the public agent endpoints).

    A key acts as the person who created it, with the role they hold in the
    key's workspace now, so removing or demoting them stops the key too. A key
    with no recorded creator is supported only outside Cloud.
    """
    if api_key.created_by is None:
        await require_creator(None, api_key.organization_id)
        return
    return await ensure_creator_permission(
        api_key.created_by, api_key.organization_id, permission
    )


async def ensure_creator_permission(
    creator_id: int, organization_id: int, permission: Perm
) -> UserModel | None:
    """Validate the creator of a workspace credential against its own workspace."""
    if not creator_id or not organization_id:
        raise HTTPException(401, "Missing credential owner or organization")
    creator = await require_creator(creator_id, organization_id)
    role = await _stored_role(SimpleNamespace(id=creator_id), organization_id)
    if role is None:
        raise HTTPException(
            status_code=401,
            detail="Credential owner is no longer a member of this organization",
        )
    if permission not in permissions_for_role(role):
        raise permission_denied(permission)
    return creator


def ensure_permission(context: AuthContext, permission: Perm) -> None:
    """Imperative check for code that already holds an AuthContext."""
    if permission not in context.permissions:
        raise permission_denied(permission)
