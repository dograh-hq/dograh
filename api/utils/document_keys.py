"""Match the original knowledge base upload before accessing its contents."""

from uuid import UUID

from api.utils.storage_keys import KNOWLEDGE_BASE_PREFIX, is_plain_filename


def document_upload_id(key: object, organization_id: int, filename: str) -> str | None:
    """Return the upload UUID only for an exact workspace and filename match."""
    if not isinstance(key, str) or not is_plain_filename(filename):
        return None
    prefix = f"{KNOWLEDGE_BASE_PREFIX}/{organization_id}/"
    if not key.startswith(prefix):
        return None
    upload_id, separator, name = key[len(prefix) :].partition("/")
    if not separator or name != filename:
        return None
    try:
        return upload_id if str(UUID(upload_id)) == upload_id else None
    except ValueError:
        return None


def is_document_key(
    key: object, organization_id: int, document_uuid: str, filename: str
) -> bool:
    return (
        bool(document_uuid)
        and document_upload_id(key, organization_id, filename) == document_uuid
    )
