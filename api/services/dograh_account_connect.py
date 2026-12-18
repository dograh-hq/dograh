"""Connect a self-hosted organization to a Dograh account.

The install starts a request at MPS and verifies email inline or waits for
browser approval. The first poll after approval carries a service key on
the approving account; it goes straight into the
organization's Dograh connection, and never reaches the browser.
"""

import asyncio
import hashlib
from urllib.parse import urlsplit

from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError

from api.constants import REDIS_URL
from api.db import db_client
from api.errors.mps import MPSUnavailableError
from api.schemas.dograh_account_connect import (
    AccountConnectPoll,
    AccountConnectStart,
    DograhAccountStatus,
    EmailConnectStart,
    EmailConnectVerifyResponse,
)
from api.services.configuration.model_connections import (
    dograh_key_connection_uuids,
    dograh_model_configuration_spec,
)
from api.services.mps_service_key_client import mps_service_key_client

_INSTALL_NAME_LIMIT = 80


def _connect_owner_key(organization_id: int, device_code: str) -> str:
    return (
        f"dograh_connect_owner:{organization_id}:"
        + hashlib.sha256(device_code.encode()).hexdigest()
    )


def _connect_owner_store():
    return Redis.from_url(
        REDIS_URL, decode_responses=True, socket_connect_timeout=5, socket_timeout=5
    )


async def _store_connect_owner(organization_id, user_id, request):
    # Ownership lasts only as long as the challenge, including abandoned starts
    # and resends. Redis shares this binding across API workers.
    try:
        async with _connect_owner_store() as redis:
            await redis.set(
                _connect_owner_key(organization_id, request.device_code),
                str(user_id),
                ex=request.expires_in,
            )
    except RedisError:
        raise HTTPException(
            503, "Unable to save this connection request. Please retry."
        ) from None


async def start_email_connect(
    *,
    organization_id: int,
    user_id: int,
    email: str,
    install_url: str | None,
    created_by: str,
):
    started = await mps_service_key_client.email_account_connect(
        "start",
        {
            "email": email,
            "install_name": install_name_for(install_url),
            "created_by": created_by,
        },
    )
    result = EmailConnectStart.model_validate(started)
    await _store_connect_owner(organization_id, user_id, result)
    return result


async def require_connect_owner(organization_id: int, user_id: int, device_code: str):
    try:
        async with _connect_owner_store() as redis:
            owner = await redis.get(_connect_owner_key(organization_id, device_code))
    except RedisError:
        raise HTTPException(
            503, "Unable to verify this connection request. Please retry."
        ) from None
    if owner != str(user_id):
        raise HTTPException(
            404, "This connection request does not belong to your session"
        )


async def verify_email_connect(
    *, organization_id: int, user_id: int, device_code: str, code: str
):
    await require_connect_owner(organization_id, user_id, device_code)
    result = await mps_service_key_client.email_account_connect(
        "verify", {"device_code": device_code, "code": code}
    )
    return EmailConnectVerifyResponse.model_validate(result)


async def confirm_email_connect(
    *, organization_id: int, user_id: int, device_code: str, team_id: str
):
    await require_connect_owner(organization_id, user_id, device_code)
    await mps_service_key_client.email_account_connect(
        "confirm", {"device_code": device_code, "team_id": team_id}
    )
    return await poll_account_connect(organization_id, device_code)


async def get_dograh_account_status(organization_id: int) -> DograhAccountStatus:
    """Whether the organization has a Dograh key that MPS still accepts.

    Checks the same key the agent builder and other Dograh features run on.
    When MPS cannot be reached the key is reported as connected: offering to
    connect again would not help, and the feature reports the outage itself.
    """
    service_key = await mps_service_key_client.find_runtime_service_key(organization_id)
    if not service_key:
        return DograhAccountStatus(status="missing")
    try:
        accepted = await asyncio.to_thread(
            mps_service_key_client.validate_service_key,
            service_key,
            organization_id=organization_id,
        )
    except MPSUnavailableError:
        accepted = True
    return DograhAccountStatus(status="connected" if accepted else "invalid")


def install_name_for(install_url: str | None) -> str:
    """How the approval page names this install: the host people reach it on.

    Only this host label goes to MPS, never the URL itself. MPS sits behind an
    AWS WAF whose SSRF and RFI rules (``EC2MetaDataSSRF_BODY``,
    ``GenericRFI_BODY``) reject any request body holding a loopback or IP URL,
    which is every default install (``http://localhost:3010``). A bare host
    such as ``localhost:3010`` passes.
    """
    host = urlsplit(install_url or "").netloc
    return (host or "Self-hosted Dograh")[:_INSTALL_NAME_LIMIT]


async def start_account_connect(
    *, install_url: str | None, created_by: str, organization_id: int, user_id: int
) -> AccountConnectStart:
    started = await mps_service_key_client.start_account_connect(
        install_name=install_name_for(install_url),
        created_by=created_by,
    )
    result = AccountConnectStart.model_validate(started)
    await _store_connect_owner(organization_id, user_id, result)
    return result


async def poll_account_connect(
    organization_id: int, device_code: str
) -> AccountConnectPoll:
    # Save a receipt in the same transaction as the credentials. A lost reply
    # (including a lost MPS acknowledgement) must not repeat a catalog mutation.
    receipt_key = (
        "dograh_account_connect:" + hashlib.sha256(device_code.encode()).hexdigest()
    )
    state = await db_client.get_configuration_values(organization_id, [receipt_key])
    if receipt_key in state:
        await mps_service_key_client.acknowledge_account_connect(device_code)
        return AccountConnectPoll.model_validate(state[receipt_key])

    result = await mps_service_key_client.poll_account_connect(device_code)
    status = result.get("status")
    if status != "approved":
        known = {"pending", "denied", "expired", "collected"}
        return AccountConnectPoll(status=status if status in known else "pending")

    saved = await db_client.store_connected_service_key(
        organization_id,
        receipt_key=receipt_key,
        service_key=result["service_key"],
        team_name=result.get("team_name"),
        key_prefix=result.get("key_prefix"),
        configuration_for=dograh_model_configuration_spec,
        key_connections_for=dograh_key_connection_uuids,
    )
    await mps_service_key_client.acknowledge_account_connect(device_code)
    return AccountConnectPoll.model_validate(saved)
