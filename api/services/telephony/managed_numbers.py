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
from api.errors.mps import MPSRequestRejectedError, MPSUnavailableError
from api.services.mps_service_key_client import mps_service_key_client
from api.services.telephony import registry
from api.services.telephony.registry import MANAGED_BY, ProviderSpec
from api.utils.telephony_address import normalize_telephony_address

# Under ``extra_metadata[PROVIDER_METADATA_KEY]``.
RENTAL_KEY = "rental"

# Keep provider eligibility visible for the Buy number preview during the pause.
NUMBER_RENTALS_ENABLED = False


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
    """Provider eligibility for the Buy number control, independent of the sales pause."""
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
    if isinstance(rental, dict) and (
        rental.get("rental_id") or rental.get("idempotency_key")
    ):
        return rental
    return None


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
    if not NUMBER_RENTALS_ENABLED:
        raise ManagedNumberError(
            "Phone number rentals are coming soon.", status_code=403
        )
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
    # Disabling sales must not trap an already-authorized attempt. Only
    # allow a new reservation if this provider is still selling numbers.
    spec = managed_rental_spec(configuration)
    if spec is None:
        raise ManagedNumberError(
            "Numbers can only be bought on a Dograh-managed configuration."
        )
    allow_new = (
        NUMBER_RENTALS_ENABLED and number_purchase_spec(configuration) is not None
    )

    def purchase_params():
        try:
            return spec.managed_provisioning.number_purchase_params(
                configuration.credentials or {}
            )
        except ValueError as e:
            raise ManagedNumberError(str(e)) from e

    # Validate before creating a reservation. During a pause only a matching
    # retry needs provider settings, so defer validation until we find one.
    params = purchase_params() if allow_new else None

    canonical = normalize_telephony_address(number).canonical
    try:
        row = await db_client.reserve_number_purchase(
            organization_id,
            configuration.id,
            canonical,
            idempotency_key,
            label,
            allow_new=allow_new,
        )
    except TelephonyPhoneNumberConflictError as exc:
        raise ManagedNumberError(
            f"{canonical} is already configured in this organization.", status_code=409
        ) from exc
    if row is None:
        if not NUMBER_RENTALS_ENABLED:
            raise ManagedNumberError(
                "Phone number rentals are coming soon.", status_code=403
            )
        if not allow_new:
            raise ManagedNumberError(
                "New number purchases are disabled.", status_code=409
            )
        raise ManagedNumberError(
            "Configuration is no longer available.", status_code=409
        )

    previous = rental_of(row)
    if row.telephony_configuration_id != configuration.id or not previous:
        raise ManagedNumberError(
            f"{canonical} is already configured in this organization.", status_code=409
        )
    if previous.get("status") not in ("active", "purchasing"):
        raise ManagedNumberError(
            "Remove the previous rental from this configuration before buying the number again.",
            status_code=409,
        )
    if previous.get("rental_id"):
        # Already bound to an MPS rental. Polling will finish a pending purchase.
        return row
    if previous.get("idempotency_key") != idempotency_key:
        raise ManagedNumberError(
            "A purchase for this number is pending. Retry the original purchase.",
            status_code=409,
        )

    try:
        rental = await mps_service_key_client.buy_managed_number(
            spec.name,
            organization_id=organization_id,
            created_by=created_by,
            number=canonical,
            idempotency_key=idempotency_key,
            params=params if params is not None else purchase_params(),
        )
    except MPSRequestRejectedError as e:
        if e.code != "purchase_in_progress":
            await db_client.discard_number_reservation(
                organization_id, row.id, idempotency_key
            )
        raise _rejected(e) from e

    if normalize_telephony_address(rental["number"]).canonical != canonical:
        raise MPSUnavailableError("buy_managed_number")
    saved = await db_client.apply_rental_snapshot(
        configuration.id, organization_id, rental, reservation_id=row.id
    )
    if saved is None:
        raise MPSUnavailableError("buy_managed_number")
    return saved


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
    if rental is None:
        return False
    if not _is_managed(configuration) or not rental.get("rental_id"):
        raise ManagedNumberError(
            "This rental cannot be released yet. Confirm the purchase first.",
            status_code=409,
        )
    rental_id = str(rental["rental_id"])
    try:
        snapshot = await mps_service_key_client.release_managed_number(
            configuration.provider,
            organization_id=organization_id,
            created_by=created_by,
            rental_id=rental_id,
        )
    except MPSRequestRejectedError as e:
        if e.status_code != 404 or e.code != "not_found":
            raise _rejected(e) from e
        # MPS has no such rental for this organization, so nothing is billed.
        logger.warning(
            "MPS has no rental {} for organization {}, removing the local row",
            rental_id,
            organization_id,
        )
        snapshot = {"rental_id": rental_id, "status": "released"}
    # MPS also returns a terminal "failed" for a purchase that was already
    # unwound. Never infer a release from a 2xx response alone.
    status = snapshot.get("status")
    if snapshot.get("rental_id") != rental_id or status not in (
        "released",
        "failed",
        "releasing",
    ):
        logger.warning(
            "MPS did not confirm release of rental {} for organization {}",
            rental_id,
            organization_id,
        )
        raise MPSUnavailableError("release_managed_number")

    # Disable routing before detaching, even if provider cleanup later fails.
    await db_client.apply_rental_snapshot(configuration.id, organization_id, snapshot)
    if status == "releasing":
        raise ManagedNumberError(
            "The carrier is still releasing this number. Try again after the release completes.",
            status_code=409,
        )
    return True
