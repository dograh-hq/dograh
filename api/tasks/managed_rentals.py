"""Pull rental state from MPS. MPS never calls Dograh."""

from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.services.mps_service_key_client import mps_service_key_client


async def sync_managed_rentals(_ctx):
    if DEPLOYMENT_MODE == "oss":
        return
    after = 0
    while configs := await db_client.managed_rental_configurations(after):
        for config in configs:
            after = config.id
            cursor = 0
            try:
                while True:
                    page = await mps_service_key_client.managed_rental_page(
                        config.provider, config.organization_id, cursor
                    )
                    for rental in page["rentals"]:
                        await db_client.apply_rental_snapshot(
                            config.id, config.organization_id, rental
                        )
                    next_cursor = page.get("next_cursor")
                    if next_cursor is None:
                        break
                    if next_cursor <= cursor:
                        raise ValueError("Invalid MPS rental cursor")
                    cursor = next_cursor
            except Exception as exc:
                logger.warning(
                    "Rental sync failed for configuration {} ({})",
                    config.id,
                    type(exc).__name__,
                )
