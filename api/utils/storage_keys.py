"""Ownership checks for object storage keys.

Every tenant's files share one bucket and the backend reads it with a single
identity, so a key that came from a client (a request body, or a row a client
wrote) must be checked against the organization before it is read, copied or
overwritten.
"""

import re
from typing import NamedTuple

from api.constants import DEPLOYMENT_MODE

# Keep redirects and user-issued downloads on the same lifetime.
CLOUD_DOWNLOAD_TTL = 45


def download_expiration(requested: int = 3600) -> int:
    if DEPLOYMENT_MODE == "saas":
        return min(requested, CLOUD_DOWNLOAD_TTL)
    return requested


AMBIENT_NOISE_PREFIX = "ambient-noise"
CAMPAIGNS_PREFIX = "campaigns"
KNOWLEDGE_BASE_PREFIX = "knowledge_base"
RECORDINGS_PREFIX = "recordings"


def is_plain_filename(filename: object) -> bool:
    """A single object-key segment. Reject path components and control characters."""
    return (
        isinstance(filename, str)
        and filename not in ("", ".", "..")
        and not re.search(r"[/\\\x00-\x1f\x7f]", filename)
    )


def storage_id(value: str) -> int | None:
    """Canonical positive PostgreSQL integer, including on untrusted URL paths."""
    if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
        return None
    number = int(value)
    return number if number <= 2_147_483_647 else None


class UploadKey(NamedTuple):
    prefix: str
    organization_id: int
    parts: tuple[str, ...]


def parse_upload_key(key: object) -> UploadKey | None:
    """Recognize workspace uploads only. Call artifacts have separate authorization."""
    if not isinstance(key, str):
        return None
    parts = key.split("/")
    if len(parts) < 3 or not all(is_plain_filename(part) for part in parts):
        return None
    prefix, owner, *rest = parts
    organization_id = storage_id(owner)
    if organization_id is None:
        return None
    if prefix == RECORDINGS_PREFIX:
        # Older uploads include a workflow id before the immutable upload id.
        if len(rest) == 3 and storage_id(rest[0]) is not None:
            upload_id = rest[1]
        elif len(rest) == 2 and rest[0] != "noveum":
            upload_id = rest[0]
        else:
            return None
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", upload_id):
            return None
    elif prefix == AMBIENT_NOISE_PREFIX:
        if len(rest) != 2 or storage_id(rest[0]) is None:
            return None
    elif prefix == CAMPAIGNS_PREFIX:
        if len(rest) != 1:
            return None
    elif prefix == KNOWLEDGE_BASE_PREFIX:
        if len(rest) != 2:
            return None
    else:
        return None
    return UploadKey(prefix, organization_id, tuple(rest))


def upload_key_refusal(key: object, organization_id: int) -> str:
    """Why a client's upload key was refused, for the security log.

    Call artifacts carry no workspace id, so their owner is unknown here.
    """
    prefix, _, rest = key.partition("/") if isinstance(key, str) else ("", "", "")
    if prefix in (
        AMBIENT_NOISE_PREFIX,
        CAMPAIGNS_PREFIX,
        KNOWLEDGE_BASE_PREFIX,
        RECORDINGS_PREFIX,
    ):
        owner = storage_id(rest.partition("/")[0])
        if owner is not None:
            same = owner == organization_id
            return "document_mismatch" if same else "other_workspace"
    if prefix in (RECORDINGS_PREFIX, "transcripts") and rest:
        return "call_artifact"
    return "malformed"


def is_organization_storage_key(key: object, organization_id: int, prefix: str) -> bool:
    upload = parse_upload_key(key)
    return (
        upload is not None
        and upload.organization_id == organization_id
        and upload.prefix == prefix
    )


def is_organization_recording_key(
    key: object, organization_id: int, *, initial_recording_id: str | None = None
) -> bool:
    """Match the issued ID on registration only. Renames leave the key unchanged."""
    upload = parse_upload_key(key)
    if (
        not upload
        or upload.prefix != RECORDINGS_PREFIX
        or upload.organization_id != organization_id
    ):
        return False
    return initial_recording_id is None or (
        len(upload.parts) == 2 and upload.parts[0] == initial_recording_id
    )


def is_organization_audio_key(key: object, organization_id: int) -> bool:
    upload = parse_upload_key(key)
    return (
        upload is not None
        and upload.organization_id == organization_id
        and upload.prefix in (AMBIENT_NOISE_PREFIX, RECORDINGS_PREFIX)
    )
