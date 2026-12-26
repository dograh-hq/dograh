"""Limits shared by request validation, storage signing and the generated UI."""

from dataclasses import dataclass

from api.services.knowledge_base_limits import MAX_FILE_SIZE_BYTES


@dataclass(frozen=True)
class UploadLimits:
    max_bytes: int
    expires_in: int = 1800


DOCUMENT = UploadLimits(MAX_FILE_SIZE_BYTES)
RECORDING = UploadLimits(5 * 1024 * 1024)
CAMPAIGN_CSV = UploadLimits(10 * 1024 * 1024, expires_in=900)
AMBIENT_NOISE = UploadLimits(10 * 1024 * 1024)
