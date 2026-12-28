"""Short-lived grants from the superadmin API to a trusted Stack UI server."""

import hashlib
import json
import secrets

from fastapi import HTTPException
from loguru import logger
from redis.asyncio import Redis
from redis.exceptions import RedisError

from api.constants import (
    AUTH_PROVIDER,
    IMPERSONATION_ALLOWED_ORIGINS,
    IMPERSONATION_EXCHANGE_SECRET,
    REDIS_URL,
    STACK_AUTH_PROJECT_ID,
)
from api.db import db_client
from api.services.auth.stack_auth import StackAuthSessionError, stackauth

GRANT_SECONDS = 30


def exchange_secret() -> str:
    if (
        AUTH_PROVIDER != "stack"
        or not STACK_AUTH_PROJECT_ID
        or len(IMPERSONATION_EXCHANGE_SECRET) < 32
    ):
        raise HTTPException(503, "Impersonation is not configured.")
    return IMPERSONATION_EXCHANGE_SECRET


def check_destination(destination: str) -> None:
    if not destination or destination not in IMPERSONATION_ALLOWED_ORIGINS:
        raise HTTPException(403, "Impersonation is not enabled for this deployment.")


def _store():
    return Redis.from_url(
        REDIS_URL, decode_responses=True, socket_connect_timeout=3, socket_timeout=3
    )


def _key(code: str, destination: str, challenge: str) -> str:
    # GETDEL can only consume the grant when *all* the bindings match. Neither
    # the browser verifier nor the code itself is stored in Redis.
    binding = json.dumps([STACK_AUTH_PROJECT_ID, destination, challenge, code])
    return "impersonation:" + hashlib.sha256(binding.encode()).hexdigest()


async def issue_grant(
    *, actor_id: int, target: str, destination: str, challenge: str
) -> str:
    exchange_secret()
    check_destination(destination)
    code = secrets.token_urlsafe(32)
    try:
        async with _store() as redis:
            await redis.set(
                _key(code, destination, challenge),
                json.dumps({"actor_id": actor_id, "target": target}),
                ex=GRANT_SECONDS,
            )
    except RedisError:
        raise HTTPException(503, "Unable to start impersonation.") from None
    return code


async def redeem_grant(
    *, code: str, destination: str, verifier: str, project_id: str
) -> str:
    check_destination(destination)
    if project_id != STACK_AUTH_PROJECT_ID:
        raise HTTPException(403, "Wrong Stack project.")
    challenge = hashlib.sha256(verifier.encode()).hexdigest()
    try:
        async with _store() as redis:
            raw = await redis.getdel(_key(code, destination, challenge))
    except RedisError:
        raise HTTPException(503, "Unable to redeem impersonation request.") from None
    if not raw:
        raise HTTPException(403, "Invalid or expired impersonation request.")

    grant = json.loads(raw)
    actor_id, target = grant["actor_id"], grant["target"]
    outcome = "failed"
    try:
        actor = await db_client.get_user_by_id(actor_id)
        if not actor or not actor.is_superuser:
            raise HTTPException(403, "Superadmin access required.")
        try:
            session = await stackauth.impersonate(target)
        except StackAuthSessionError:
            raise HTTPException(
                502, "Failed to create impersonation session."
            ) from None
        token = session.get("refresh_token") if isinstance(session, dict) else None
        if not isinstance(token, str) or not token:
            raise HTTPException(502, "Failed to create impersonation session.")
        outcome = "issued"
        return token
    finally:
        logger.bind(
            security_event="superuser_impersonation",
            actor_user_id=actor_id,
            target_provider_id=target,
            destination=destination,
            outcome=outcome,
        ).warning("Superuser impersonation {}", outcome)
