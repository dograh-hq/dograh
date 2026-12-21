"""Account admission for the hosted deployment, independent of product edition.

Local installs authenticate with their own provider. Workspace permissions
and resource ownership are enforced by core in every deployment.
"""

import hashlib
import ipaddress
from functools import lru_cache
from importlib import import_module
from typing import Protocol

from fastapi import HTTPException

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.db.models import UserModel


class AccountPolicy(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def authorize(
        self,
        *,
        action: str,
        user_id: str | None,
        team_id: str | None,
        identity: dict | None = None,
    ) -> None: ...
    async def provision_workspace(self, user_id: str, team_id: str | None) -> None: ...
    async def consume(
        self,
        *,
        action: str,
        organization,
        user_id: str | None,
        units: int,
        workflow_run_id: int | None = None,
    ) -> None: ...


@lru_cache(maxsize=1)
def _provider() -> AccountPolicy:
    return import_module("dograh_cloud.adapter").CloudPolicy()


async def start() -> None:
    if DEPLOYMENT_MODE == "saas":
        await _provider().start()


async def stop() -> None:
    if DEPLOYMENT_MODE == "saas" and _provider.cache_info().currsize:
        try:
            await _provider().stop()
        finally:
            _provider.cache_clear()


async def require_session(identity: dict, team_id: str | None) -> None:
    """Use only an identity authenticated by the configured provider."""
    if DEPLOYMENT_MODE == "saas":
        await _provider().authorize(
            action="session",
            user_id=identity.get("id"),
            team_id=team_id,
            identity=identity,
        )


def signup_signals(user_id: str) -> dict[str, str]:
    """Match Connect's source and mailbox digests, using authenticated context only."""
    from api.services.auth.depends import workspace_session
    from api.services.content_access import audit_fields

    session = workspace_session.get()
    if not session or session.provider_id != user_id or not session.verified_email:
        return {}
    try:
        address = ipaddress.ip_address(audit_fields().get("peer_address"))
    except ValueError:
        return {}
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    source = (
        str(ipaddress.ip_network(f"{address}/64", strict=False))
        if address.version == 6
        else str(address)
    )
    return {
        "source": hashlib.sha256(source.encode()).hexdigest(),
        "mailbox": hashlib.sha256(
            session.verified_email.strip().casefold().encode()
        ).hexdigest(),
    }


async def require_provisioning(user_id: str | None, team_id: str | None = None) -> None:
    """Check a new provider workspace or the first regional registration of a team."""
    if DEPLOYMENT_MODE != "saas":
        return
    if not user_id:
        raise HTTPException(403, "Workspace creator unavailable.")
    await _provider().provision_workspace(user_id, team_id)


async def _organization(organization_id: int):
    org = (
        await db_client.get_organization_by_id(organization_id)
        if organization_id
        else None
    )
    if not org or not org.provider_id:
        raise HTTPException(403, "Workspace unavailable.")
    return org


async def require_creator(
    creator_id: int | None, organization_id: int, *, owner=None
) -> UserModel | None:
    if DEPLOYMENT_MODE != "saas":
        return
    if not creator_id:
        raise HTTPException(403, "Credential owner unavailable.")
    if owner is None:
        owner = await db_client.get_user_by_id(creator_id)
    if not owner or owner.id != creator_id or not owner.provider_id:
        raise HTTPException(403, "Credential owner unavailable.")
    org = await _organization(organization_id)
    await _provider().authorize(
        action="credential", user_id=owner.provider_id, team_id=org.provider_id
    )
    return owner


async def consume(
    action: str,
    organization_id: int,
    *,
    user=None,
    units: int = 1,
    workflow_run_id: int | None = None,
) -> None:
    """Charge a budget only after verifying the caller's authority for this operation."""
    if DEPLOYMENT_MODE == "saas":
        org = await _organization(organization_id)
        await _provider().consume(
            action=action,
            organization=org,
            user_id=user.provider_id if user else None,
            units=units,
            workflow_run_id=workflow_run_id,
        )
