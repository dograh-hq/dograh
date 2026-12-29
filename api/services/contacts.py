"""Resolve optional workspace contact hooks before taking a database connection."""

import asyncio

from loguru import logger

from api.services.enterprise import ContactDirectory, enterprise
from api.services.entitlements import Feature, has_feature


async def contact_directory(organization_id: int | None) -> ContactDirectory | None:
    if organization_id is None:
        return None
    directory = enterprise().contacts
    if directory is None:
        return None
    try:
        async with asyncio.timeout(0.5):
            if await has_feature(organization_id, Feature.CONTACT_HUB):
                return directory
    except Exception as exc:  # noqa: BLE001 - optional enrichment cannot reject calls
        # Optional capture must not make call admission depend on licensing uptime.
        logger.warning(
            "Contact access unavailable for workspace {} ({})",
            organization_id,
            type(exc).__name__,
        )
    return None


async def inbound_lead_context(
    organization_id: int, workflow_id: int, phone: str
) -> dict:
    try:
        async with asyncio.timeout(0.5):
            directory = await contact_directory(organization_id)
            if directory:
                return await directory.lookup(organization_id, workflow_id, phone)
    except Exception as exc:  # noqa: BLE001 - optional enrichment cannot reject calls
        logger.warning(
            "Contact lookup unavailable for workflow {} ({})",
            workflow_id,
            type(exc).__name__,
        )
    return {}
