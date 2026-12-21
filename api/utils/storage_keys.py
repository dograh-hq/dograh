"""Ownership checks for object storage keys.

Every tenant's files share one bucket and the backend reads it with a single
identity, so a key that came from a client (a request body, or a row a client
wrote) must be checked against the organization before it is read, copied or
overwritten.
"""

AMBIENT_NOISE_PREFIX = "ambient-noise"
CAMPAIGNS_PREFIX = "campaigns"
KNOWLEDGE_BASE_PREFIX = "knowledge_base"
RECORDINGS_PREFIX = "recordings"

# ``recordings/{run_id}/...`` also holds call artifacts, keyed by run rather
# than organization, so these names can never be a recording id.
_CALL_ARTIFACT_SEGMENTS = ("noveum",)


def _owned_segments(key, organization_id: int, prefix: str) -> list[str] | None:
    """Path segments below ``{prefix}/{organization_id}/``, or None if outside it."""
    if not isinstance(key, str) or "\\" in key:
        return None
    root = f"{prefix}/{organization_id}/"
    if not key.startswith(root):
        return None
    segments = key[len(root) :].split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        return None
    return segments


def is_organization_storage_key(key, organization_id: int, prefix: str) -> bool:
    """Whether ``key`` lies inside ``{prefix}/{organization_id}/``."""
    return _owned_segments(key, organization_id, prefix) is not None


def is_organization_recording_key(key, organization_id: int) -> bool:
    """Whether ``key`` is an uploaded recording of the organization.

    Recordings are ``recordings/{organization_id}/{recording_id}/{filename}``.
    The extra segment keeps them apart from call artifacts such as
    ``recordings/{run_id}/user.wav``, whose number is a run id.
    """
    segments = _owned_segments(key, organization_id, RECORDINGS_PREFIX)
    return (
        segments is not None
        and len(segments) >= 2
        and segments[0] not in _CALL_ARTIFACT_SEGMENTS
    )


def is_organization_audio_key(key, organization_id: int) -> bool:
    """Whether ``key`` is audio the organization uploaded for its agents."""
    return is_organization_storage_key(
        key, organization_id, AMBIENT_NOISE_PREFIX
    ) or is_organization_recording_key(key, organization_id)


def is_plain_filename(filename) -> bool:
    """Whether ``filename`` is a single path segment, safe to append to a key."""
    return (
        isinstance(filename, str)
        and filename not in ("", ".", "..")
        and "/" not in filename
        and "\\" not in filename
    )
