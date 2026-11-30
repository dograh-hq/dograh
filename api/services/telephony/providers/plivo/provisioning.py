"""Credentials for the Plivo configuration Dograh provisions at signup.

Hosted only. MPS holds the deployment's main Plivo account and creates one
subaccount per organization; Dograh only ever sees the subaccount's own
credentials. The configuration row itself is created by the shared
managed-configuration path (``services/telephony/managed_configurations``).
"""

from typing import Any

from api import constants
from api.services.mps_service_key_client import mps_service_key_client

MANAGED_CONFIGURATION_NAME = "Dograh Plivo"


def managed_plivo_enabled() -> bool:
    """Hosted deployments whose MPS core has a Plivo main account."""
    return constants.DEPLOYMENT_MODE != "oss" and constants.MANAGED_PLIVO_ENABLED


async def fetch_managed_plivo_credentials(
    mps_organization_id: int | None, created_by: str
) -> dict[str, Any]:
    """The organization's MPS-owned Plivo subaccount, as stored credentials.

    The save hook then creates the subaccount's Application, whose answer URL
    names this deployment's API.
    """
    subaccount = await mps_service_key_client.ensure_plivo_subaccount(
        organization_id=mps_organization_id,
        created_by=created_by,
    )
    return {
        "auth_id": subaccount["auth_id"],
        "auth_token": subaccount["auth_token"],
        "provisioning_id": subaccount["provisioning_id"],
    }


def plivo_number_purchase_params(credentials: dict[str, Any]) -> dict[str, Any]:
    """Bind a rented number to the configuration's own Application.

    Its answer URL is Dograh's inbound dispatcher, so the number reaches the
    agent assigned to it without any per-number webhook setup.
    """
    application_id = credentials.get("application_id")
    if not application_id:
        raise ValueError(
            "This Plivo configuration has no Application yet; save it once so "
            "Dograh creates one, then buy the number."
        )
    return {"app_id": str(application_id)}
