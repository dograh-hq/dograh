from contextvars import ContextVar
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Query, WebSocket
from loguru import logger

from api.constants import AUTH_PROVIDER, DEPLOYMENT_MODE, DOGRAH_DEPLOYMENT_ID
from api.db import db_client
from api.db.models import UserModel
from api.enums import PostHogEvent
from api.services import account_policy
from api.services.auth.stack_auth import stackauth
from api.services.authz.permissions import Role
from api.services.mps_billing import ensure_signup_grant
from api.services.organization_bootstrap import ensure_organization_bootstrapped
from api.services.posthog_client import capture_event, set_person_properties
from api.services.posthog_tenant import identify_account, tenant_groups
from api.utils.auth import decode_jwt_token
from api.utils.request_actor import clear_actor, set_actor

# Set on the user object returned by ``get_user``: the caller's role in their
# selected organization (None when they have no workspace). Read by
# ``api.services.authz.context``; routes never look at it directly.
ORGANIZATION_ROLE_ATTR = "organization_role"


async def require_local_auth() -> None:
    """Reject email/password auth requests outside OSS (local) deployments.

    The auth router stays mounted in every mode so the OpenAPI spec — and the
    clients generated from it — don't vary with AUTH_PROVIDER; the gate has to
    happen at request time. Without it, the SaaS deployment accepts
    unauthenticated signups that mint oss_* users bypassing Stack Auth.
    """
    if AUTH_PROVIDER != "local":
        raise HTTPException(status_code=404, detail="Not found")


@dataclass(frozen=True, repr=False)
class StackWorkspaceSession:
    provider_id: str
    access_token: str
    verified_email: str | None
    deleted_team_id: str | None = None


workspace_session: ContextVar[StackWorkspaceSession | None] = ContextVar(
    "stack_workspace_session", default=None
)


async def get_user(
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> UserModel:
    return await _authenticate_user(authorization, x_api_key, allow_teamless=False)


async def get_workspace_user(
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> UserModel:
    """Workspace discovery, creation and invitation acceptance also serve teamless users."""
    return await _authenticate_user(authorization, x_api_key, allow_teamless=True)


async def _authenticate_user(authorization, x_api_key, *, allow_teamless):
    clear_actor()
    user = await _resolve_user(authorization, x_api_key, allow_teamless=allow_teamless)
    set_actor(user)
    return user


async def _resolve_user(authorization, x_api_key, *, allow_teamless):
    workspace_session.set(None)
    # ------------------------------------------------------------------
    # Check if API key is provided (takes precedence)
    # ------------------------------------------------------------------
    if x_api_key:
        return await _handle_api_key_auth(x_api_key)

    # ------------------------------------------------------------------
    # Check if we're using local (email/password) auth
    # ------------------------------------------------------------------
    if AUTH_PROVIDER == "local":
        return await _handle_oss_auth(authorization)

    # ------------------------------------------------------------------
    # 1. Validate and fetch the authenticated Stack user
    # ------------------------------------------------------------------

    stack_user = await stackauth.get_user(authorization)
    if stack_user is None:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # ------------------------------------------------------------------
    # 2. Ensure the user has a team (Stack "selected_team_id")
    # ------------------------------------------------------------------

    selected_team_id: str | None = stack_user.get("selected_team_id")
    if not selected_team_id and stack_user.get("selected_team"):
        selected_team_id = stack_user["selected_team"].get("id")

    await account_policy.require_session(stack_user, selected_team_id)
    if not selected_team_id and not allow_teamless:
        raise HTTPException(status_code=400, detail="No team selected")

    # ------------------------------------------------------------------
    # 3. Persist/Fetch the local User model
    # ------------------------------------------------------------------

    try:
        (
            user_model,
            user_was_created,
        ) = await db_client.get_or_create_user_by_provider_id(stack_user["id"])

        # Sync email from Stack Auth if available and not already set
        stack_email = stack_user.get("primary_email_verified") and stack_user.get(
            "primary_email"
        )
        if stack_email and user_model.email != stack_email:
            existing = await db_client.get_user_by_email(stack_email)
            if existing is None or existing.id == user_model.id:
                await db_client.update_user_email(user_model.id, stack_email)
                user_model.email = stack_email

        if user_was_created:
            capture_event(
                distinct_id=str(stack_user["id"]),
                event=PostHogEvent.SIGNED_UP,
                properties={
                    "auth_provider": "stack",
                    "organization_provider_id": selected_team_id,
                    "deployment_id": DOGRAH_DEPLOYMENT_ID,
                },
            )
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error while creating user from database {e}"
        )

    # ------------------------------------------------------------------
    workspace_session.set(
        StackWorkspaceSession(stack_user["id"], authorization, stack_email or None)
    )
    if not selected_team_id:
        user_model.selected_organization_id = None
        setattr(user_model, ORGANIZATION_ROLE_ATTR, None)
        return user_model

    # 4. Persist Organization (team) and mapping in local database
    # ------------------------------------------------------------------

    try:
        (
            organization,
            org_was_created,
        ) = await db_client.get_or_create_organization_by_provider_id(
            org_provider_id=selected_team_id,
            user_id=user_model.id,
            authorize_registration=lambda: account_policy.require_provisioning(
                stack_user["id"], selected_team_id
            ),
        )
        # Stack can still select a team after the workspace was deleted in
        # Dograh. Never rejoin, provision or issue grants for that workspace.
        if getattr(organization, "deleted_at", None) is not None:
            if not allow_teamless:
                raise HTTPException(
                    status_code=403, detail="This workspace was deleted."
                )
            workspace_session.set(
                StackWorkspaceSession(
                    stack_user["id"],
                    authorization,
                    stack_email or None,
                    selected_team_id,
                )
            )
            user_model.selected_organization_id = None
            setattr(user_model, ORGANIZATION_ROLE_ATTR, None)
            return user_model
        identify_account(
            selected_team_id,
            name=_stack_team_name(stack_user),
            distinct_id=str(stack_user["id"]),
        )
        if org_was_created:
            _sync_created_organization_to_posthog(
                organization=organization,
                stack_user=stack_user,
            )

        # Stack owns the team name; mirror it so workspaces have a display name.
        team_name = _stack_team_name(stack_user)
        if team_name and getattr(organization, "name", None) != team_name:
            await db_client.set_organization_name_if_changed(organization.id, team_name)

        # Stack decides who is on the team; the role lives in our membership
        # row. A member we have not seen before gets a row now: owner if they
        # are the first member, otherwise their invited role or the team default.
        role = await db_client.get_membership_role(user_model.id, organization.id)
        if role is None:
            role = await db_client.join_organization(
                user_model.id,
                organization.id,
                default_role=getattr(organization, "default_member_role", None)
                or Role.ADMIN.value,
                verified_email=stack_email or None,
            )
        setattr(user_model, ORGANIZATION_ROLE_ATTR, role)

        # Check if user's selected organization differs from the current organization
        if user_model.selected_organization_id != organization.id:
            # Update user's selected organization
            await db_client.update_user_selected_organization(
                user_model.id, organization.id
            )

            # Update the user_model object to reflect the change
            user_model.selected_organization_id = organization.id

            _associate_user_with_posthog_organization(
                user=user_model,
                organization=organization,
                stack_user=stack_user,
                org_was_created=org_was_created,
            )

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to map user to organization: {exc}",
        )

    # Deliberately outside the org-mapping branch above: provisioning is keyed
    # on whether the organization is actually configured, not on whether this
    # request happened to create it or switch the user into it. That is what
    # lets a failed attempt be retried instead of stranding the organization
    # with no model configuration forever. It is safe to call every request —
    # it self-limits to one indexed read once the organization is provisioned.
    await ensure_organization_bootstrapped(
        organization.id,
        created_by=str(stack_user["id"]),
    )

    # Only admitted accounts reach trial provisioning.
    # Retry on later authenticated requests if MPS was unavailable at signup.
    await ensure_signup_grant(organization.id, created_by=str(stack_user["id"]))

    return user_model


async def get_service_key_user(
    user: UserModel = Depends(get_user),
    authorization: Annotated[str | None, Header()] = None,
) -> UserModel:
    """Hosted account keys require a verified email.

    Self-hosted installs never mint keys here; they connect a Dograh account
    and collect a key bound to it (``routes/dograh_account_connect``).
    """
    if DEPLOYMENT_MODE == "oss":
        raise HTTPException(
            status_code=403,
            detail="Connect your Dograh account on the Models page to use Dograh models",
        )
    return await get_verified_stack_user(user, authorization)


@dataclass(frozen=True)
class VerifiedStackIdentity:
    """A signed-in user, with the Stack identity that verified them."""

    user: UserModel
    identity: dict

    @property
    def team_name(self) -> str | None:
        return _stack_team_name(self.identity)


async def get_verified_stack_user(
    user: UserModel = Depends(get_user),
    authorization: Annotated[str | None, Header()] = None,
) -> UserModel:
    """Key issuance requires a current verified Stack identity, never OSS/API auth."""
    return (await get_verified_stack_identity(user, authorization)).user


async def get_verified_stack_identity(
    user: UserModel = Depends(get_user),
    authorization: Annotated[str | None, Header()] = None,
) -> VerifiedStackIdentity:
    """Like ``get_verified_stack_user``, keeping the identity Stack returned."""
    if AUTH_PROVIDER != "stack" or DEPLOYMENT_MODE == "oss":
        raise HTTPException(
            status_code=403,
            detail="Get a service key at https://app.dograh.com/get-service-key",
        )
    identity = await stackauth.get_user(authorization)
    if not identity or str(identity.get("id")) != str(user.provider_id):
        raise HTTPException(
            status_code=401, detail="Sign in with your verified email to create a key"
        )
    if not identity.get("primary_email_verified") or not identity.get("primary_email"):
        raise HTTPException(
            status_code=403, detail="Verify your email before creating a service key"
        )
    team_id = identity.get("selected_team_id") or (
        identity.get("selected_team") or {}
    ).get("id")
    await account_policy.require_session(identity, team_id)
    organization = await db_client.get_organization_by_id(user.selected_organization_id)
    if not team_id or not organization or organization.provider_id != team_id:
        raise HTTPException(
            status_code=403, detail="Selected team does not match your organization"
        )
    return VerifiedStackIdentity(user=user, identity=identity)


def _stack_team_name(stack_user: dict) -> str | None:
    return (stack_user.get("selected_team") or {}).get("display_name") or None


def _sync_created_organization_to_posthog(
    *,
    organization,
    stack_user: dict | None = None,
    created_by_provider_id: str | None = None,
) -> None:
    """Record organization_created in the new organization's account group.

    The group itself is identified by get_user, for new and existing accounts.
    """
    try:
        organization_provider_id = getattr(organization, "provider_id", None)
        created_by = created_by_provider_id
        if created_by is None and stack_user and stack_user.get("id"):
            created_by = str(stack_user["id"])
        if not created_by:
            return
        capture_event(
            distinct_id=created_by,
            event=PostHogEvent.ORGANIZATION_CREATED,
            properties={
                "organization_provider_id": organization_provider_id,
                "auth_provider": "stack",
                "created_by_provider_id": created_by,
                "deployment_id": DOGRAH_DEPLOYMENT_ID,
            },
            groups=tenant_groups(organization_provider_id),
        )
    except Exception:
        logger.exception("Failed to sync created organization to PostHog")


def _associate_user_with_posthog_organization(
    *,
    user: UserModel,
    organization,
    stack_user: dict | None = None,
    user_distinct_id: str | None = None,
    org_was_created: bool,
    selected_organization_provider_id: str | None = None,
) -> None:
    """Attach the Stack user to the PostHog account group."""
    try:
        organization_provider_id = getattr(organization, "provider_id", None)
        if user_distinct_id is None:
            if stack_user and stack_user.get("id"):
                user_distinct_id = str(stack_user["id"])
            else:
                user_distinct_id = str(user.provider_id)
        person_properties = {
            "user_provider_id": user_distinct_id,
            "selected_organization_provider_id": (
                selected_organization_provider_id or organization_provider_id
            ),
        }
        if user.email:
            person_properties["email"] = user.email
        set_person_properties(user_distinct_id, person_properties)
        event_properties = {
            "organization_provider_id": organization_provider_id,
            "auth_provider": "stack",
            "organization_was_created": org_was_created,
            "deployment_id": DOGRAH_DEPLOYMENT_ID,
        }

        capture_event(
            distinct_id=user_distinct_id,
            event=PostHogEvent.ORGANIZATION_USER_ASSOCIATED,
            properties=event_properties,
            groups=tenant_groups(organization_provider_id),
        )
    except Exception:
        logger.exception("Failed to associate user with PostHog organization")


async def get_user_with_selected_organization(
    user: Annotated[UserModel, Depends(get_user)],
) -> UserModel:
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    return user


async def get_local_session_user(
    authorization: Annotated[str | None, Header()] = None,
) -> UserModel:
    """Authenticate a local session without accepting API keys or requiring a workspace."""
    await require_local_auth()
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header required")

    # Remove "Bearer " prefix if present
    token = (
        authorization.replace("Bearer ", "")
        if authorization.startswith("Bearer ")
        else authorization
    )

    if not token:
        raise HTTPException(status_code=401, detail="Invalid authorization token")

    try:
        payload = decode_jwt_token(token)
        user = await db_client.get_user_by_id(int(payload["sub"]))
        if user is None:
            raise HTTPException(status_code=401, detail="User not found")
        # Sessions issued before versioning remain valid until the first change.
        if payload.get("password_version", 0) != user.password_version:
            raise HTTPException(status_code=401, detail="Please sign in again")
        return user
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


async def _handle_oss_auth(authorization: str | None) -> UserModel:
    user = await get_local_session_user(authorization)
    await _resolve_local_membership(user)

    # Deliberately outside the try above: a provisioning failure must not be
    # reported to the user as an expired token.
    if user.selected_organization_id:
        await ensure_organization_bootstrapped(
            user.selected_organization_id,
            created_by=user.provider_id,
        )

    return user


async def _resolve_local_membership(user: UserModel) -> None:
    """Check the user still belongs to their selected workspace and load their role.

    The token only proves who the user is. If they were removed from the
    workspace they had selected, move them to another one they belong to, or
    to none; they must never keep acting in a workspace they left.
    """
    role = None
    if user.selected_organization_id:
        role = await db_client.get_membership_role(
            user.id, user.selected_organization_id
        )
        if role is None:
            memberships = await db_client.list_user_memberships(user.id)
            fallback = memberships[0] if memberships else None
            new_organization_id = fallback.organization_id if fallback else None
            await db_client.update_user_selected_organization(
                user.id, new_organization_id
            )
            user.selected_organization_id = new_organization_id
            role = fallback.role if fallback else None
    setattr(user, ORGANIZATION_ROLE_ATTR, role)


async def _handle_api_key_auth(api_key: str) -> UserModel:
    """
    Handle authentication via X-API-Key header.
    Returns the user who created the API key with the correct organization context.
    """
    # Validate the API key
    api_key_model = await db_client.validate_api_key(api_key)

    if not api_key_model:
        raise HTTPException(status_code=401, detail="Invalid or expired API key")

    # API key must have a created_by user
    if not api_key_model.created_by:
        raise HTTPException(status_code=401, detail="API key has no associated user")

    # Get the user who created this API key
    user = await db_client.get_user_by_id(api_key_model.created_by)
    if not user:
        raise HTTPException(status_code=401, detail="API key owner not found")
    await account_policy.require_creator(
        api_key_model.created_by, api_key_model.organization_id, owner=user
    )

    # An API key acts as the person who created it, with the role they hold
    # in the key's organization *now*. Once they leave the organization (or
    # lose a permission) the key does too.
    role = None
    if api_key_model.organization_id:
        role = await db_client.get_membership_role(
            user.id, api_key_model.organization_id
        )
        if role is None:
            raise HTTPException(
                status_code=401,
                detail="API key owner is no longer a member of this organization",
            )

    # A workspace credential only carries permissions in its own workspace.
    user.is_superuser = False
    user.api_key_id = getattr(api_key_model, "id", None)
    user.selected_organization_id = api_key_model.organization_id
    setattr(user, ORGANIZATION_ROLE_ATTR, role)

    logger.debug(
        f"Authenticated via API key: {api_key_model.key_prefix}... "
        f"(user_id={user.id}, org_id={api_key_model.organization_id})"
    )

    return user


async def get_superuser(
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> UserModel:
    """
    Dependency to check if the authenticated user is a superuser.
    Raises HTTPException if user is not authenticated or not a superuser.
    """
    if x_api_key:
        raise HTTPException(403, "A superuser session is required.")
    user = await get_user(authorization)

    if not user.is_superuser:
        raise HTTPException(
            status_code=403, detail="Access denied. Superuser privileges required."
        )

    return user


async def get_user_ws(
    websocket: WebSocket,
    token: str = Query(None),
    api_key: str = Query(None, alias="api_key"),
) -> UserModel:
    """
    WebSocket authentication dependency.
    Browser clients can offer ["dograh.bearer", token] as WebSocket
    subprotocols to keep the bearer token out of request URLs and access logs.
    """
    api_key = api_key or websocket.headers.get("x-api-key")
    protocols = websocket.scope.get("subprotocols", [])
    if (
        not token
        and not api_key
        and len(protocols) == 2
        and protocols[0] == "dograh.bearer"
    ):
        token = protocols[1]
    if not token and not api_key:
        await websocket.close(code=1008, reason="Missing authentication token")
        raise HTTPException(status_code=401, detail="Missing authentication token")

    try:
        # API key takes precedence
        if api_key:
            user = await get_user(None, api_key)
        else:
            # Use the same logic as get_user but with token from query
            authorization = f"Bearer {token}"
            user = await get_user(authorization, None)
        return user
    except HTTPException as e:
        await websocket.close(code=1008, reason=e.detail)
        raise
