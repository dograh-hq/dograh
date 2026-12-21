"""Issue a size-limited POST for one exact workspace object."""

from dataclasses import dataclass

from fastapi import HTTPException
from loguru import logger

from api.schemas.storage import UploadForm
from api.services.filesystem.base import BaseFileSystem
from api.services.filesystem.errors import storage_error_details
from api.services.knowledge_base_limits import MAX_FILE_SIZE_BYTES
from api.utils.storage_keys import (
    AMBIENT_NOISE_PREFIX,
    CAMPAIGNS_PREFIX,
    KNOWLEDGE_BASE_PREFIX,
    RECORDINGS_PREFIX,
    parse_upload_key,
)


@dataclass(frozen=True)
class UploadLimits:
    max_bytes: int
    expires_in: int = 1800


DOCUMENT = UploadLimits(MAX_FILE_SIZE_BYTES)
RECORDING = UploadLimits(5 * 1024 * 1024)
CAMPAIGN_CSV = UploadLimits(10 * 1024 * 1024, expires_in=900)
AMBIENT_NOISE = UploadLimits(10 * 1024 * 1024)

_LIMITS = {
    KNOWLEDGE_BASE_PREFIX: DOCUMENT,
    RECORDINGS_PREFIX: RECORDING,
    CAMPAIGNS_PREFIX: CAMPAIGN_CSV,
    AMBIENT_NOISE_PREFIX: AMBIENT_NOISE,
}


async def create_upload_form(
    storage: BaseFileSystem,
    *,
    organization_id: int,
    key: str,
    content_type: str,
    file_size: int | None = None,
) -> UploadForm:
    upload = parse_upload_key(key)
    # S3 expands form variables. In particular, boto signs a prefix instead
    # of an exact key when a key ends with the filename placeholder.
    if not upload or upload.organization_id != organization_id or "${" in key:
        raise HTTPException(400, "Invalid upload key")
    if (
        not content_type.strip()
        or "${" in content_type
        or any(ord(c) < 32 or ord(c) == 127 for c in content_type)
    ):
        raise HTTPException(400, "Invalid upload content type")

    limits = _LIMITS.get(upload.prefix)
    if limits is None:
        raise HTTPException(400, "Unsupported upload type")
    if file_size is not None and not 0 < file_size <= limits.max_bytes:
        raise HTTPException(400, "Invalid upload size")

    try:
        post = await storage.aget_presigned_post(
            file_path=key,
            content_type=content_type,
            max_size=file_size if file_size is not None else limits.max_bytes,
            expiration=limits.expires_in,
        )
        form = UploadForm(
            upload_url=post["url"],
            upload_fields=post["fields"],
            expires_in=limits.expires_in,
        )
    except Exception as exc:
        logger.error(
            "Failed to sign {} upload ({})", upload.prefix, storage_error_details(exc)
        )
        raise HTTPException(500, "Failed to generate upload form") from None
    logger.info(
        "Signed {} upload form for organization {} with lifetime {}s",
        upload.prefix,
        organization_id,
        limits.expires_in,
    )
    return form
