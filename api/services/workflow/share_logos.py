"""Static share logos. Only normalized PNGs enter the workflow's object namespace."""

import asyncio
import base64
import hashlib
import re
import tempfile
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

from fastapi import HTTPException
from loguru import logger
from PIL import Image, ImageDraw, ImageOps, ImageStat

from api.db import db_client
from api.services.storage import storage_fs

LOGO_PREFIX = "share-logos/"
LOGO_GRACE_PERIOD = timedelta(days=1)
MAX_LOGO_BYTES = 2 * 1024 * 1024
LOGO_ID_PATTERN = r"^[0-9a-f]{64}$"


def _key(organization_id: int, workflow_id: int, logo_id: str) -> str:
    if not re.fullmatch(LOGO_ID_PATTERN, logo_id):
        raise ValueError("Invalid logo ID")
    return f"{LOGO_PREFIX}{organization_id}/{workflow_id}/{logo_id}.png"


def _ensure_contrast(image: Image.Image) -> Image.Image:
    """Keep light wordmarks legible on the white call page and preview."""
    alpha = image.getchannel("A")
    if not alpha.getbbox():
        raise HTTPException(422, "Choose a logo with visible content.")
    if ImageStat.Stat(image.convert("L"), alpha).mean[0] < 190:
        return image

    padding = 16
    image.thumbnail((512 - 2 * padding, 256 - 2 * padding), Image.Resampling.LANCZOS)
    tile = Image.new("RGBA", (image.width + 2 * padding, image.height + 2 * padding))
    ImageDraw.Draw(tile).rounded_rectangle(
        (0, 0, tile.width - 1, tile.height - 1), radius=16, fill="#142c2d"
    )
    tile.alpha_composite(image, (padding, padding))
    return tile


def _normalize(raw: bytes) -> bytes:
    try:
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as image:
            if image.width * image.height > 12_000_000 or max(image.size) > 8192:
                raise HTTPException(422, "Choose a smaller logo (up to 12 megapixels).")
            if getattr(image, "is_animated", False):
                raise HTTPException(422, "Choose a still image for your logo.")
            image.thumbnail((512, 512), Image.Resampling.LANCZOS)
            image = ImageOps.exif_transpose(image).convert("RGBA")
            image = _ensure_contrast(image)
            image.thumbnail((512, 256), Image.Resampling.LANCZOS)
            # Do not publish EXIF, text chunks, embedded profiles or trailing bytes.
            image.info.clear()
            output = BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Choose a valid PNG, JPEG or WebP logo.") from exc


async def store_logo(organization_id: int, workflow_id: int, raw: bytes) -> str:
    if len(raw) > MAX_LOGO_BYTES:
        raise HTTPException(413, "Choose a logo up to 2 MB.")
    png = await asyncio.to_thread(_normalize, raw)
    # Duplicates can safely reuse an immutable image. Replacements get a new ID.
    logo_id = hashlib.sha256(png).hexdigest()
    key = _key(organization_id, workflow_id, logo_id)
    async with db_client.share_logo_storage_guard(
        workflow_id, organization_id
    ) as exists:
        if not exists:
            raise HTTPException(404, "Agent not found.")
        if not await storage_fs.acreate_file_from_bytes(key, png):
            raise HTTPException(503, "Could not store this logo. Try again.")
    return logo_id


async def require_logo(organization_id: int, workflow_id: int, logo_id: str | None):
    if logo_id and not await storage_fs.aget_file_metadata(
        _key(organization_id, workflow_id, logo_id)
    ):
        raise HTTPException(422, "Logo unavailable. Upload the image again.")


async def logo_data_url(
    organization_id: int, workflow_id: int, logo_id: str | None
) -> str | None:
    """Keep storage keys private and avoid exposing a second public link."""
    if not logo_id:
        return None
    try:
        async with asyncio.timeout(2):
            key = _key(organization_id, workflow_id, logo_id)
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "logo.png"
                if not await storage_fs.adownload_file(key, str(path)):
                    return None
                png = await asyncio.to_thread(path.read_bytes)
            if hashlib.sha256(png).hexdigest() == logo_id:
                return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    except Exception as exc:  # noqa: BLE001 - a storage outage must not prevent a call
        logger.warning("Share logo unavailable ({})", type(exc).__name__)
    return None


async def sweep_share_logos(ctx, *, now: datetime | None = None) -> int:
    """Reclaim unlinked uploads, including those from failed or abandoned saves."""
    cutoff = (now or datetime.now(UTC)) - LOGO_GRACE_PERIOD
    removed = 0
    async for key, modified in storage_fs.aiter_files(LOGO_PREFIX):
        if modified >= cutoff:
            continue
        match = re.fullmatch(
            re.escape(LOGO_PREFIX)
            + r"([1-9][0-9]{0,9})/([1-9][0-9]{0,9})/([0-9a-f]{64})\.png",
            key,
        )
        if not match:
            continue
        org, workflow, logo_id = match.groups()
        try:
            async with db_client.share_logo_storage_guard(
                int(workflow), int(org), delete_if_unused=logo_id
            ) as unused:
                if not unused:
                    continue
                # Uploading identical content refreshes the same key. It may have
                # happened after the listing but before we took the workflow lock.
                metadata = await storage_fs.aget_file_metadata(key)
                if (
                    metadata
                    and metadata.get("modified_at")
                    and metadata["modified_at"] < cutoff
                ):
                    await storage_fs.adelete_file(key)
                    removed += 1
        except Exception as exc:  # noqa: BLE001 - leave this object for the next sweep
            logger.warning("Share logo cleanup failed ({})", type(exc).__name__)
    return removed
