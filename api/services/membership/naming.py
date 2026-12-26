"""Display names for workspaces."""

MAX_WORKSPACE_NAME_LENGTH = 80


def default_workspace_name(name: str | None, email: str | None) -> str:
    """Name given to the workspace created for a new sign-up."""
    owner = " ".join((name or "").split()) or (email or "").split("@")[0].strip()
    if not owner:
        return "My workspace"
    suffix = "'s workspace"
    # Keep the result a name the rename rule accepts.
    return owner[: MAX_WORKSPACE_NAME_LENGTH - len(suffix)].rstrip() + suffix


def display_workspace_name(name: str | None, organization_id: int) -> str:
    """Name to show for a workspace, including ones created before names existed."""
    return (name or "").strip() or f"Workspace {organization_id}"


def clean_workspace_name(name: str) -> str:
    """Normalise a user-supplied name; raises ValueError if it is unusable."""
    cleaned = " ".join(name.split())
    if not cleaned:
        raise ValueError("Workspace name cannot be empty")
    if len(cleaned) > MAX_WORKSPACE_NAME_LENGTH:
        raise ValueError(
            f"Workspace name cannot be longer than {MAX_WORKSPACE_NAME_LENGTH} characters"
        )
    return cleaned
