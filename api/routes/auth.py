from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from api.constants import ENABLE_SIGNUP
from api.db import db_client
from api.db.models import UserModel
from api.enums import PostHogEvent
from api.routes.secret_safe import SecretSafeRoute
from api.schemas.auth import (
    AuthResponse,
    ChangePasswordRequest,
    LoginRequest,
    SignupRequest,
    UserResponse,
)
from api.services.auth.depends import (
    get_local_session_user,
    get_user,
    require_local_auth,
)
from api.services.auth.password import change_local_password
from api.services.auth.rate_limit import (
    AuthRateLimiter,
    client_ip,
    enforce_login_rate_limit,
    enforce_signup_rate_limit,
    get_auth_rate_limiter,
    reset_login_email_limit,
)
from api.services.authz.permissions import Role
from api.services.membership.naming import default_workspace_name
from api.services.organization_bootstrap import ensure_organization_bootstrapped
from api.services.posthog_client import capture_event
from api.services.posthog_tenant import tenant_properties
from api.utils.auth import create_jwt_token, hash_password, verify_password

router = APIRouter(
    prefix="/auth",
    tags=["auth"],
    route_class=SecretSafeRoute,
)


@router.post(
    "/signup",
    response_model=AuthResponse,
    dependencies=[Depends(require_local_auth)],
)
async def signup(
    request: SignupRequest,
    http_request: Request,
    limiter: AuthRateLimiter = Depends(get_auth_rate_limiter),
):
    if not ENABLE_SIGNUP:
        raise HTTPException(status_code=403, detail="Signup is disabled")

    await enforce_signup_rate_limit(limiter, ip=client_ip(http_request))

    # Check if email is already taken
    existing_user = await db_client.get_user_by_email(request.email)
    if existing_user:
        raise HTTPException(status_code=409, detail="Email already registered")

    # Hash password and create user
    hashed = hash_password(request.password)
    user = await db_client.create_user_with_email(
        email=request.email,
        password_hash=hashed,
        name=request.name,
    )

    # Create organization for the user
    org_provider_id = f"org_{user.provider_id}"
    organization, _ = await db_client.get_or_create_organization_by_provider_id(
        org_provider_id=org_provider_id, user_id=user.id
    )
    await db_client.update_organization_profile(
        organization.id, name=default_workspace_name(request.name, request.email)
    )

    # Link user to organization
    await db_client.add_user_to_organization(
        user.id, organization.id, role=Role.OWNER.value
    )
    await db_client.update_user_selected_organization(user.id, organization.id)

    # Create default service configuration. This never raises, so signup still
    # succeeds if MPS is down; `_handle_oss_auth` re-enters bootstrap on the
    # user's subsequent authenticated requests, so a failure here is recovered
    # rather than permanent. Doing it here anyway means the common case has a
    # model configuration and SIP connectivity by the time the UI first loads.
    await ensure_organization_bootstrapped(
        organization.id,
        created_by=user.provider_id,
    )

    # Create JWT token
    token = create_jwt_token(user.id, request.email)

    capture_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.SIGNED_UP,
        properties={
            **await tenant_properties(organization.id),
            "auth_provider": "local",
        },
    )

    return AuthResponse(
        token=token,
        user=UserResponse(
            id=user.id,
            email=user.email,
            name=request.name,
            organization_id=organization.id,
            provider_id=user.provider_id,
        ),
    )


@router.post(
    "/login",
    response_model=AuthResponse,
    dependencies=[Depends(require_local_auth)],
)
async def login(
    request: LoginRequest,
    http_request: Request,
    limiter: AuthRateLimiter = Depends(get_auth_rate_limiter),
):
    await enforce_login_rate_limit(
        limiter, email=request.email, ip=client_ip(http_request)
    )

    # Look up user by email
    user = await db_client.get_user_by_email(request.email)
    if not user or not user.password_hash:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    # Verify password
    if not verify_password(request.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    await reset_login_email_limit(limiter, email=request.email)

    capture_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.SIGNED_IN,
        properties={
            **await tenant_properties(user.selected_organization_id),
            "auth_provider": "local",
        },
    )

    return _local_session(user, user.password_version)


@router.post("/change-password")
async def change_password(
    request: ChangePasswordRequest,
    user: Annotated[UserModel, Depends(get_local_session_user)],
) -> AuthResponse:
    """Change the signed-in local user's password and replace their session."""
    version = await change_local_password(
        user,
        request.current_password.get_secret_value(),
        request.new_password.get_secret_value(),
    )
    return _local_session(user, version)


def _local_session(user: UserModel, version: int) -> AuthResponse:
    return AuthResponse(
        token=create_jwt_token(user.id, user.email, version),
        user=UserResponse(
            id=user.id,
            email=user.email,
            organization_id=user.selected_organization_id,
            provider_id=user.provider_id,
        ),
    )


@router.get("/me", response_model=UserResponse)
async def get_current_user(user: UserModel = Depends(get_user)):
    return UserResponse(
        id=user.id,
        email=user.email,
        organization_id=user.selected_organization_id,
        provider_id=user.provider_id,
    )
