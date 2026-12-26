"""Connect a self-hosted install to a Dograh account.

Self-hosted installs use ``/email/*`` for inline verification, or ``/start``
and ``/poll`` for browser approval. The hosted app calls the
``/requests`` routes for the signed-in person, whose verified email and
selected team decide which account the install's key draws on. ``/status``
answers, in either deployment mode, whether the organization has a usable
Dograh key at all.
"""

from fastapi import APIRouter, Depends, HTTPException

from api.constants import DEPLOYMENT_MODE
from api.db.models import UserModel
from api.schemas.dograh_account_connect import (
    AccountConnectDecision,
    AccountConnectPoll,
    AccountConnectPollRequest,
    AccountConnectRequest,
    AccountConnectStart,
    AccountConnectStartRequest,
    DograhAccountStatus,
    EmailConnectConfirmRequest,
    EmailConnectStart,
    EmailConnectStartRequest,
    EmailConnectVerifyRequest,
    EmailConnectVerifyResponse,
)
from api.services.auth.depends import (
    VerifiedStackIdentity,
    get_verified_stack_identity,
    get_verified_stack_user,
)
from api.services.authz.context import require
from api.services.authz.permissions import Perm
from api.services.dograh_account_connect import (
    confirm_email_connect,
    get_dograh_account_status,
    poll_account_connect,
    require_connect_owner,
    start_account_connect,
    start_email_connect,
    verify_email_connect,
)
from api.services.mps_service_key_client import mps_service_key_client

router = APIRouter(prefix="/dograh-account/connect", tags=["dograh-account"])


def _require_self_hosted() -> None:
    if DEPLOYMENT_MODE != "oss":
        raise HTTPException(
            status_code=404,
            detail="Only self-hosted installations connect to a Dograh account",
        )


@router.post(
    "/email/start",
    response_model=EmailConnectStart,
    operation_id="start_dograh_email_connect",
)
async def email_start(
    request: EmailConnectStartRequest,
    user: UserModel = Depends(require(Perm.CREDENTIALS_MANAGE)),
):
    _require_self_hosted()
    return await start_email_connect(
        organization_id=user.selected_organization_id,
        user_id=user.id,
        email=str(request.email),
        install_url=request.install_url,
        created_by=str(user.provider_id),
    )


@router.post(
    "/email/verify",
    response_model=EmailConnectVerifyResponse,
    operation_id="verify_dograh_email_connect",
)
async def email_verify(
    request: EmailConnectVerifyRequest,
    user: UserModel = Depends(require(Perm.CREDENTIALS_MANAGE)),
):
    _require_self_hosted()
    return await verify_email_connect(
        organization_id=user.selected_organization_id,
        user_id=user.id,
        **request.model_dump(),
    )


@router.post(
    "/email/confirm",
    response_model=AccountConnectPoll,
    operation_id="confirm_dograh_email_connect",
)
async def email_confirm(
    request: EmailConnectConfirmRequest,
    user: UserModel = Depends(require(Perm.CREDENTIALS_MANAGE)),
):
    _require_self_hosted()
    return await confirm_email_connect(
        organization_id=user.selected_organization_id,
        user_id=user.id,
        device_code=request.device_code,
        team_id=str(request.team_id),
    )


@router.get(
    "/status",
    response_model=DograhAccountStatus,
    operation_id="get_dograh_account_status",
)
async def get_status(
    user: UserModel = Depends(require(Perm.SETTINGS_READ)),
) -> DograhAccountStatus:
    return await get_dograh_account_status(user.selected_organization_id)


@router.post(
    "/start",
    response_model=AccountConnectStart,
    operation_id="start_dograh_account_connect",
)
async def start(
    request: AccountConnectStartRequest,
    user: UserModel = Depends(require(Perm.CREDENTIALS_MANAGE)),
) -> AccountConnectStart:
    _require_self_hosted()
    return await start_account_connect(
        install_url=request.install_url,
        created_by=str(user.provider_id),
        organization_id=user.selected_organization_id,
        user_id=user.id,
    )


@router.post(
    "/poll",
    response_model=AccountConnectPoll,
    operation_id="poll_dograh_account_connect",
)
async def poll(
    request: AccountConnectPollRequest,
    user: UserModel = Depends(require(Perm.CREDENTIALS_MANAGE)),
) -> AccountConnectPoll:
    _require_self_hosted()
    await require_connect_owner(
        user.selected_organization_id, user.id, request.device_code
    )
    return await poll_account_connect(
        user.selected_organization_id, request.device_code
    )


@router.get(
    "/requests/{user_code}",
    response_model=AccountConnectRequest,
    operation_id="get_dograh_account_connect_request",
    dependencies=[Depends(require(Perm.CREDENTIALS_MANAGE))],
)
async def get_request(
    user_code: str, user: UserModel = Depends(get_verified_stack_user)
) -> AccountConnectRequest:
    found = await mps_service_key_client.get_account_connect_request(
        user_code,
        organization_id=user.selected_organization_id,
        created_by=str(user.provider_id),
    )
    return AccountConnectRequest.model_validate(found)


@router.post(
    "/requests/{user_code}/approve",
    response_model=AccountConnectDecision,
    operation_id="approve_dograh_account_connect_request",
    dependencies=[Depends(require(Perm.CREDENTIALS_MANAGE))],
)
async def approve(
    user_code: str,
    verified: VerifiedStackIdentity = Depends(get_verified_stack_identity),
) -> AccountConnectDecision:
    # The install shows the team name once it is connected.
    await mps_service_key_client.decide_account_connect_request(
        user_code,
        approve=True,
        organization_id=verified.user.selected_organization_id,
        created_by=str(verified.user.provider_id),
        team_name=verified.team_name,
    )
    return AccountConnectDecision(status="approved")


@router.post(
    "/requests/{user_code}/deny",
    response_model=AccountConnectDecision,
    operation_id="deny_dograh_account_connect_request",
    dependencies=[Depends(require(Perm.CREDENTIALS_MANAGE))],
)
async def deny(
    user_code: str, user: UserModel = Depends(get_verified_stack_user)
) -> AccountConnectDecision:
    await mps_service_key_client.decide_account_connect_request(
        user_code,
        approve=False,
        organization_id=user.selected_organization_id,
        created_by=str(user.provider_id),
    )
    return AccountConnectDecision(status="denied")
