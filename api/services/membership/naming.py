"""Display names for workspaces."""

MAX_WORKSPACE_NAME_LENGTH = 80


def default_workspace_name(name: str | None, email: str | None) -> str:
    """Name given to the workspace created for a new sign-up."""
    owner = (name or "").strip() or (email or "").split("@")[0].strip()
    return f"{owner}'s workspace" if owner else "My workspace"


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
