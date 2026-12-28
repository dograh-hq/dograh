"""Distribution of public announcements. Personal state stays on each installation."""

import os
import re
from importlib import import_module
from pathlib import Path
from types import ModuleType

import httpx
from loguru import logger

from api.constants import APP_VERSION, DEPLOYMENT_MODE
from api.db import db_client
from api.db.models import UserModel
from api.db.product_update_client import UpdateAudience
from api.schemas.product_update_catalog import MAX_CATALOG_BYTES, ProductUpdateCatalog
from api.services.enterprise import enterprise
from api.services.entitlements import enabled_features, is_hosted

FEED_URL = "https://app.dograh.com/api/updates/v1/feed"
ASSETS = Path(__file__).resolve().parents[1] / "assets"
LAUNCH_CATALOG = ASSETS / "product-updates-launch.json"
SNAPSHOT = ASSETS / "product-updates.json"


def updates_mode() -> str:
    mode = os.getenv("DOGRAH_UPDATES_MODE", "online")
    if mode == "publisher" and DEPLOYMENT_MODE == "saas" and enterprise().cloud_build:
        return mode
    return mode if mode in {"online", "bundled"} else "disabled"


def cloud_publisher() -> ModuleType | None:
    """Only the primary hosted API and worker load the pinned private package."""
    if updates_mode() == "publisher":
        return import_module("dograh_cloud.product_updates")
    return None


async def update_audience(user: UserModel) -> UpdateAudience:
    version = APP_VERSION.removeprefix("v")
    return UpdateAudience(
        publisher=updates_mode() == "publisher",
        hosted=is_hosted(),
        version=tuple(map(int, version.split(".")))
        if re.fullmatch(r"\d+\.\d+\.\d+", version)
        else None,
        features=frozenset(
            f.value for f in await enabled_features(user.selected_organization_id)
        ),
    )


async def fetch_catalog() -> ProductUpdateCatalog:
    # Fixed public URL, no per-installation parameters, credentials or redirects.
    async with (
        httpx.AsyncClient(timeout=8) as client,
        client.stream("GET", FEED_URL) as response,
    ):
        response.raise_for_status()
        payload = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=65536):
            payload.extend(chunk)
            if len(payload) > MAX_CATALOG_BYTES:
                raise ValueError("Product updates feed exceeds size limit")
    return ProductUpdateCatalog.model_validate_json(payload)


async def sync_product_updates(ctx: dict) -> None:
    mode = updates_mode()
    if publisher := cloud_publisher():
        await publisher.initialize()
        return
    if mode == "disabled":
        return
    if mode == "online":
        try:
            catalog = await fetch_catalog()
        except (httpx.HTTPError, ValueError) as exc:
            # Never log response bodies or post content.
            logger.warning("Unable to refresh product updates ({})", type(exc).__name__)
        else:
            await db_client.import_product_updates(catalog)
            return
    # A snapshot can add missing posts on a fresh offline install. Revisions
    # and withdrawals prevent it from rolling a previously online install back.
    for snapshot in (SNAPSHOT, LAUNCH_CATALOG):
        if not snapshot.exists():
            continue
        try:
            catalog = ProductUpdateCatalog.from_snapshot(snapshot.read_bytes())
        except (OSError, ValueError) as exc:
            logger.warning("Unable to read bundled updates ({})", type(exc).__name__)
            continue
        await db_client.import_product_updates(catalog)
        return
    logger.warning(
        "No usable bundled product updates catalog found. Check {} and {} in the API image.",
        SNAPSHOT.name,
        LAUNCH_CATALOG.name,
    )
