"""Why a client's upload key was refused, for the security log."""

from api.utils.run_artifact_keys import parse_run_artifact_key
from api.utils.storage_keys import parse_upload_key

# Least to most serious.
_REASONS = ("malformed", "document_mismatch", "call_artifact", "other_workspace")


def _reason(key: object, organization_id: int) -> str:
    # Recordings share a prefix with call audio, so try the call layouts first.
    parsed = parse_run_artifact_key(key) or parse_upload_key(key)
    if parsed is None:
        return "malformed"
    if parsed.organization_id is None:
        return "call_artifact"  # Older call files do not say whose they are.
    if parsed.organization_id == organization_id:
        return "document_mismatch"
    return "other_workspace"


def upload_refusal_reason(organization_id: int, *keys: object) -> str:
    return max((_reason(key, organization_id) for key in keys), key=_REASONS.index)
