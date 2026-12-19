"""Pull rental state from MPS. MPS never calls Dograh."""

from datetime import UTC, datetime, timedelta
from time import monotonic

from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.errors.mps import MPSUnavailableError
from api.services.mps_service_key_client import mps_service_key_client
from api.utils.telephony_address import normalize_telephony_address

_CURSOR_KEY = "managed-rentals:last-config"
# Leave room for an in-flight page before ARQ's 240 second deadline.
_SYNC_SECONDS = 210
# Far beyond the 30s MPS purchase timeout. Age alone never clears a reservation.
_RESERVATION_WINDOW = timedelta(minutes=15)


class _InvalidRentalPage(ValueError):
    """Only static diagnostics may be logged, never the MPS payload."""


async def _sync_configuration(config):
    cursor = 0
    observed_at = datetime.now(UTC)
    live_numbers = set()
    while True:
        page = await mps_service_key_client.managed_rental_page(
            config.provider, config.organization_id, cursor
        )
        if not isinstance(page, dict) or not isinstance(page.get("rentals"), list):
            raise _InvalidRentalPage("Invalid MPS rental list")
        for rental in page["rentals"]:
            if not isinstance(rental, dict) or not all(
                isinstance(rental.get(field), str) and rental[field].strip()
                for field in ("rental_id", "status", "number")
            ):
                raise _InvalidRentalPage("Incomplete MPS rental")
            try:
                address = normalize_telephony_address(rental["number"])
            except ValueError as exc:
                raise _InvalidRentalPage("Invalid MPS rental address") from exc
            if address.address_type != "pstn":
                raise _InvalidRentalPage("Invalid MPS rental address")
            number = address.canonical
            if rental["status"] not in ("failed", "released"):
                live_numbers.add(number)
            rental = {**rental, "number": number}
            await db_client.apply_rental_snapshot(
                config.id, config.organization_id, rental, observed_at=observed_at
            )
        next_cursor = page.get("next_cursor")
        if next_cursor is None:
            # An error on any page leaves every unconfirmed reservation intact.
            await db_client.clear_stale_number_reservations(
                config.id,
                config.organization_id,
                before=observed_at - _RESERVATION_WINDOW,
                live_numbers=live_numbers,
            )
            return
        if type(next_cursor) is not int or next_cursor <= cursor:
            raise _InvalidRentalPage("Invalid MPS rental cursor")
        cursor = next_cursor


async def sync_managed_rentals(ctx):
    if DEPLOYMENT_MODE == "oss":
        return
    redis = ctx["redis"]
    deadline = monotonic() + _SYNC_SECONDS
    start = after = int(await redis.get(_CURSOR_KEY) or 0)
    wrapped = False
    while True:
        configs = await db_client.managed_rental_configurations(after)
        if not configs:
            if not start or wrapped:
                break
            after, wrapped = 0, True
            continue
        for config in configs:
            if wrapped and config.id > start:
                await redis.delete(_CURSOR_KEY)
                return
            if monotonic() >= deadline:
                return
            # Checkpoint before I/O so even cancellation inside one slow tenant
            # lets the next run reach the others. Revisit this one on wrap.
            after = config.id
            await redis.set(_CURSOR_KEY, after)
            try:
                await _sync_configuration(config)
            except MPSUnavailableError as exc:
                logger.warning(
                    "Rental sync failed for configuration {} (operation={}, status={})",
                    config.id,
                    exc.operation,
                    exc.status_code,
                )
            except Exception as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, _InvalidRentalPage)
                    else type(exc).__name__
                )
                logger.warning(
                    "Rental sync failed for configuration {} ({})", config.id, reason
                )
    await redis.delete(_CURSOR_KEY)
