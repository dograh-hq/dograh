"""Object keys for call content. Both layouts require authorization via the run."""

import re
from typing import NamedTuple

from api.utils.storage_keys import storage_id


class RunArtifactKey(NamedTuple):
    run_id: int
    organization_id: int | None
    filename: str

    def matches(self, run_id: int, organization_id: int, filename: str) -> bool:
        return (
            self.run_id == run_id
            and self.organization_id in (None, organization_id)
            and self.filename == filename
        )


_TRACKS = {"mixed.wav", "user.wav", "bot.wav", "transcript.txt"}
_NOVEUM = re.compile(r"noveum/[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+\.wav")


def build_run_artifact_key(run_id: int, filename: str, organization_id: int) -> str:
    """New run artifacts always belong to the workflow's organization."""
    if storage_id(str(organization_id)) is None:
        raise ValueError("Invalid organization")
    if storage_id(str(run_id)) is None or (
        filename not in _TRACKS and not _NOVEUM.fullmatch(filename)
    ):
        raise ValueError("Invalid run artifact")
    return f"workflow-runs/{organization_id}/{run_id}/{filename}"


def parse_run_artifact_key(key: object) -> RunArtifactKey | None:
    if not isinstance(key, str):
        return None
    organization_id = None
    match key.split("/", 3):
        case ["workflow-runs", org, run, filename]:
            organization_id = storage_id(org)
            if organization_id is None:
                return None
        case ["recordings", name] if name.endswith(".wav"):
            run, filename = name[:-4], "mixed.wav"
        case ["transcripts", name] if name.endswith(".txt"):
            run, filename = name[:-4], "transcript.txt"
        case ["recordings", run, ("user.wav" | "bot.wav") as filename]:
            pass
        case ["recordings", run, "noveum", segment]:
            filename = f"noveum/{segment}"
        case _:
            return None
    run_id = storage_id(run)
    if run_id is None or (filename not in _TRACKS and not _NOVEUM.fullmatch(filename)):
        return None
    return RunArtifactKey(run_id, organization_id, filename)
