"""Phone numbers customers rent on a Dograh-managed telephony configuration.

MPS owns each rental: it holds the provider's main account, buys and releases
the number, and charges the organization's credits, so Dograh never prices
anything. This module puts a rented number on the managed configuration as an
ordinary phone-number row, tagged with its rental under the provider-metadata
key (which an operator's edit cannot change), so that removing the row gives
the number back through MPS.

A provider offers this by setting ``ManagedProvisioning.number_purchase_params``.
"""

from typing import Any

from loguru import logger

from api.db import db_client
from api.db.models import TelephonyConfigurationModel, TelephonyPhoneNumberModel
from api.db.telephony_phone_number_client import (
    PROVIDER_METADATA_KEY,
    TelephonyPhoneNumberConflictError,
)
from api.errors.mps import MPSRequestRejectedError
from api.services.mps_service_key_client import mps_service_key_client
from api.services.telephony import registry
from api.services.telephony.registry import MANAGED_BY, ProviderSpec
from api.utils.telephony_address import normalize_telephony_address

# Under ``extra_metadata[PROVIDER_METADATA_KEY]``.
RENTAL_KEY = "rental"

# What the row keeps of MPS's rental, for display and for releasing it.
_RENTAL_FIELDS = (
    "rental_id",
    "status",
    "monthly_price_credits",
    "current_period_start",
    "current_period_end",
)


class ManagedNumberError(Exception):
    """A rental request the customer has to change before it can succeed."""

    def __init__(
        self, message: str, *, status_code: int = 400, code: str | None = None
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _is_managed(configuration: TelephonyConfigurationModel) -> bool:
    return (configuration.credentials or {}).get("managed_by") == MANAGED_BY


def managed_rental_spec(
    configuration: TelephonyConfigurationModel,
) -> ProviderSpec | None:
    """Recognize MPS-owned rental credentials even when new sales are off."""
    if not _is_managed(configuration):
        return None
    spec = registry.get_optional(configuration.provider)
    managed = spec.managed_provisioning if spec else None
    if managed is None or managed.number_purchase_params is None:
        return None
    return spec


def number_purchase_spec(
    configuration: TelephonyConfigurationModel,
) -> ProviderSpec | None:
    """The provider spec when this configuration can rent numbers right now."""
    spec = managed_rental_spec(configuration)
    if not spec or not spec.managed_provisioning.is_enabled() or configuration.inactive:
        return None
    return spec


def rental_of(phone_number: TelephonyPhoneNumberModel) -> dict[str, Any] | None:
    """The MPS rental behind a phone-number row, if Dograh rented it."""
    provider_metadata = (getattr(phone_number, "extra_metadata", None) or {}).get(
        PROVIDER_METADATA_KEY
    )
    if not isinstance(provider_metadata, dict):
        return None
    rental = provider_metadata.get(RENTAL_KEY)
    if isinstance(rental, dict) and rental.get("rental_id"):
        return rental
    return None


async def configuration_has_rented_numbers(configuration_id: int) -> bool:
    numbers = await db_client.list_phone_numbers_for_config(configuration_id)
    return any(
        rental_of(number)
        and rental_of(number).get("status") not in ("released", "failed")
        for number in numbers
    )


def _require_purchase_spec(configuration: TelephonyConfigurationModel) -> ProviderSpec:
    spec = number_purchase_spec(configuration)
    if spec is None:
        raise ManagedNumberError(
            "Numbers can only be bought on a Dograh-managed configuration."
        )
    return spec


def _rejected(error: MPSRequestRejectedError) -> ManagedNumberError:
    return ManagedNumberError(
        error.message, status_code=error.status_code, code=error.code
    )


async def search_numbers(
    configuration: TelephonyConfigurationModel,
    *,
    organization_id: int,
    created_by: str,
    country_iso: str,
    number_type: str,
    pattern: str | None,
) -> list[dict[str, Any]]:
    spec = _require_purchase_spec(configuration)
    try:
        return await mps_service_key_client.search_managed_numbers(
            spec.name,
            organization_id=organization_id,
            created_by=created_by,
            country_iso=country_iso,
            number_type=number_type,
            pattern=pattern,
        )
    except MPSRequestRejectedError as e:
        raise _rejected(e) from e


async def buy_number(
    configuration: TelephonyConfigurationModel,
    *,
    organization_id: int,
    created_by: str,
    number: str,
    idempotency_key: str,
    label: str | None = None,
) -> TelephonyPhoneNumberModel:
    """Rent ``number`` and add it to the configuration.

    Safe to retry with the same ``idempotency_key``: MPS returns the same
    rental without buying or charging again, and the row it already produced
    is returned as-is.
    """
    spec = _require_purchase_spec(configuration)
    try:
        purchase_params = spec.managed_provisioning.number_purchase_params(
            configuration.credentials or {}
        )
    except ValueError as e:
        raise ManagedNumberError(str(e)) from e

    canonical = normalize_telephony_address(number).canonical
    # Refuse before paying for a number the organization could not store:
    # addresses are unique per organization.
    existing = await db_client.get_phone_number_by_address(organization_id, canonical)
    if existing is not None:
        previous = rental_of(existing)
        if existing.telephony_configuration_id != configuration.id or not previous:
            raise ManagedNumberError(
                f"{canonical} is already configured in this organization.",
                status_code=409,
            )
        if previous.get("status") != "active":
            # A new rental would have a different ID. Returning this old row
            # would leave the new rental billed but impossible to release.
            raise ManagedNumberError(
                "Remove the previous rental from this configuration before buying the number again.",
                status_code=409,
            )
        # An earlier attempt already saved this number. Never start a new
        # carrier purchase against an occupied row, even if polling is behind.
        return existing

    try:
        rental = await mps_service_key_client.buy_managed_number(
            spec.name,
            organization_id=organization_id,
            created_by=created_by,
            number=canonical,
            idempotency_key=idempotency_key,
            params=purchase_params,
        )
    except MPSRequestRejectedError as e:
        raise _rejected(e) from e

    rental_snapshot = {field: rental.get(field) for field in _RENTAL_FIELDS}
    try:
        return await db_client.create_phone_number(
            organization_id=organization_id,
            telephony_configuration_id=configuration.id,
            address=rental["number"],
            country_code=rental.get("country_iso"),
            label=label,
            extra_metadata={PROVIDER_METADATA_KEY: {RENTAL_KEY: rental_snapshot}},
        )
    except TelephonyPhoneNumberConflictError:
        # A concurrent retry of the same purchase stored it first.
        row = await db_client.get_phone_number_by_address(
            organization_id, normalize_telephony_address(rental["number"]).canonical
        )
        if (
            row is not None
            and row.telephony_configuration_id == configuration.id
            and (rental_of(row) or {}).get("rental_id") == rental["rental_id"]
        ):
            return row
        logger.error(
            "Rented number (rental {}) for organization {} but could not store it; "
            "retrying the purchase with the same idempotency key recovers it",
            rental["rental_id"],
            organization_id,
        )
        raise


async def release_number(
    configuration: TelephonyConfigurationModel,
    phone_number: TelephonyPhoneNumberModel,
    *,
    organization_id: int,
    created_by: str,
) -> bool:
    """Give a rented number back through MPS. Returns False for other numbers.

    Irreversible: the number returns to the provider's pool. Deliberately not
    gated on the provider still offering rentals, so a switched-off provider
    can still stop billing for numbers already rented.
    """
    rental = rental_of(phone_number)
    if rental is None or not managed_rental_spec(configuration):
        return False
    try:
        await mps_service_key_client.release_managed_number(
            configuration.provider,
            organization_id=organization_id,
            created_by=created_by,
            rental_id=str(rental["rental_id"]),
        )
    except MPSRequestRejectedError as e:
        if e.status_code != 404 or e.code != "not_found":
            raise _rejected(e) from e
        # MPS has no such rental for this organization, so nothing is billed.
        logger.warning(
            "MPS has no rental {} for organization {}, removing the local row",
            rental["rental_id"],
            organization_id,
        )
    return True
