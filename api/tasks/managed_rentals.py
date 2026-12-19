"""Pull rental state from MPS. MPS never calls Dograh."""

from datetime import UTC, datetime
from time import monotonic

from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.errors.mps import MPSUnavailableError
from api.services.mps_service_key_client import mps_service_key_client

_CURSOR_KEY = "managed-rentals:last-config"
# Leave room for an in-flight page before ARQ's 240 second deadline.
_SYNC_SECONDS = 210


async def _sync_configuration(config):
    cursor = 0
    while True:
        observed_at = datetime.now(UTC)
        page = await mps_service_key_client.managed_rental_page(
            config.provider, config.organization_id, cursor
        )
        for rental in page["rentals"]:
            await db_client.apply_rental_snapshot(
                config.id, config.organization_id, rental, observed_at=observed_at
            )
        next_cursor = page.get("next_cursor")
        if next_cursor is None:
            return
        if next_cursor <= cursor:
            raise ValueError("Invalid MPS rental cursor")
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
                logger.warning(
                    "Rental sync failed for configuration {} ({})",
                    config.id,
                    type(exc).__name__,
                )
    await redis.delete(_CURSOR_KEY)
