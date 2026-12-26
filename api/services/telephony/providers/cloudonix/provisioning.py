"""Credentials for the Cloudonix configuration Dograh provisions at signup.

The configuration row itself is created by the shared managed-configuration
path (``services/telephony/managed_configurations``); this module only asks
MPS for the organization's domain and shapes the answer as credentials.
"""

from typing import Any

from api.services.mps_service_key_client import mps_service_key_client

from .config import MANAGED_BY, MANAGED_CONFIGURATION_NAME, normalize_cloudonix_domain


async def fetch_managed_cloudonix_credentials(
    mps_organization_id: int | None, created_by: str
) -> dict[str, Any]:
    """The organization's MPS-owned Cloudonix domain, as stored credentials.

    MPS owns domain creation and customer-token custody. The provider save
    hook adds the deployment-specific inbound Voice Application afterwards.
    """
    provisioning = await mps_service_key_client.ensure_cloudonix_domain(
        organization_id=mps_organization_id,
        created_by=created_by,
    )
    return {
        "bearer_token": provisioning["bearer_token"],
        "domain_id": normalize_cloudonix_domain(provisioning["domain_name"]),
        "domain_uuid": provisioning["domain_uuid"],
        "provisioning_id": provisioning["provisioning_id"],
    }


__all__ = [
    "MANAGED_BY",
    "MANAGED_CONFIGURATION_NAME",
    "fetch_managed_cloudonix_credentials",
]
