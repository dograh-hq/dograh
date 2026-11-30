"""Telephony configurations Dograh provisions for every organization.

A provider opts in with ``ProviderSpec.managed_provisioning``. MPS owns the
provider account and returns tenant-scoped credentials; this module turns them
into exactly one configuration per organization and provider. Signup bootstrap
(``services/organization_bootstrap``) runs it for every enabled provider, so a
new managed provider needs a spec entry and an MPS endpoint, nothing here.
"""

from typing import Any

from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.db.telephony_configuration_client import (
    TelephonyConfigurationConflictError,
)
from api.services.telephony import registry
from api.services.telephony.inbound_routing import assert_no_inbound_routing_conflict
from api.services.telephony.registry import MANAGED_BY, ProviderSpec


def managed_provider_specs() -> list[ProviderSpec]:
    """Providers Dograh provisions for every organization in this deployment."""
    return [
        spec
        for spec in registry.all_specs()
        if spec.managed_provisioning is not None
        and spec.managed_provisioning.is_enabled()
    ]


def find_managed_configuration(rows: list[Any], spec: ProviderSpec):
    """The row Dograh provisioned for ``spec``, never a customer's own."""
    name = spec.managed_provisioning.configuration_name
    for row in rows:
        if (
            row.name == name
            and row.provider == spec.name
            and (row.credentials or {}).get("managed_by") == MANAGED_BY
        ):
            return row
    return None


async def has_managed_configuration(organization_id: int, spec: ProviderSpec) -> bool:
    """Whether the organization already holds Dograh's configuration for ``spec``.

    Deliberately ignores rows the customer configured themselves: those carry
    their own provider credentials and are not ours to reprovision or replace.
    """
    rows = await db_client.list_telephony_configurations(organization_id)
    return find_managed_configuration(rows, spec) is not None


async def ensure_managed_configuration(
    organization_id: int,
    spec: ProviderSpec,
    *,
    created_by: str,
):
    """Ensure one MPS-backed configuration of ``spec`` for an organization.

    MPS owns the provider account and the tenant credentials. The provider's
    save hook stays responsible for deployment-specific resources, such as the
    application whose callback URL names this deployment's API.

    OSS allocations are owned by ``created_by``; hosted allocations by the
    organization. Model configuration and service-key rotation do not affect
    that identity.
    """
    managed = spec.managed_provisioning
    fetched = await managed.fetch_credentials(
        None if DEPLOYMENT_MODE == "oss" else organization_id,
        created_by,
    )
    rows = await db_client.list_telephony_configurations(organization_id)
    existing = find_managed_configuration(rows, spec)
    existing_credentials = (existing.credentials or {}) if existing else None
    credentials = {
        **(existing_credentials or {}),
        **fetched,
        "managed_by": MANAGED_BY,
    }
    if spec.preprocess_credentials_on_save is not None:
        credentials = await spec.preprocess_credentials_on_save(
            credentials, existing_credentials
        )

    if existing is not None:
        if existing.credentials != credentials:
            # MPS issues one account per organization, so a conflict here means
            # a provisioning bug rather than user input — but this still changes
            # an existing configuration's account id, so it honours the rule.
            numbers = await db_client.list_phone_numbers_for_config(existing.id)
            await assert_no_inbound_routing_conflict(
                provider=spec.name,
                credentials=credentials,
                addresses=[n.address_normalized for n in numbers],
                organization_id=organization_id,
                previous_credentials=existing_credentials or {},
                exclude_configuration_id=existing.id,
            )
            return await db_client.update_telephony_configuration(
                config_id=existing.id,
                organization_id=organization_id,
                credentials=credentials,
            )
        return existing

    try:
        return await db_client.create_telephony_configuration(
            organization_id=organization_id,
            name=managed.configuration_name,
            provider=spec.name,
            credentials=credentials,
            # Dograh provisions this row; the customer did not ask for it and
            # it cannot carry a call until they add a number or a carrier.
            # Making it the org default would point campaigns and API triggers
            # at a configuration that cannot dial yet.
            is_default_outbound=False,
        )
    except TelephonyConfigurationConflictError:
        # A concurrent signup/bootstrap may have won the unique org/name race.
        rows = await db_client.list_telephony_configurations(organization_id)
        existing = find_managed_configuration(rows, spec)
        if existing is not None:
            return existing
        logger.warning(
            "Managed {} configuration name is already occupied by an unmanaged "
            "row for organization {}",
            spec.name,
            organization_id,
        )
        raise


__all__ = [
    "MANAGED_BY",
    "ensure_managed_configuration",
    "find_managed_configuration",
    "has_managed_configuration",
    "managed_provider_specs",
]
