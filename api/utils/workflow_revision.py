"""Stable working-copy identity for optimistic builder saves and publishing."""

import hashlib
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from api.db.models import WorkflowDefinitionModel


def workflow_revision(definition: dict) -> str:
    return hashlib.sha256(
        json.dumps(definition, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class DraftChangedError(ValueError):
    """The reviewed draft is no longer the one that would go live."""


def draft_revision(draft: "WorkflowDefinitionModel") -> str:
    # A draft is edited in place. Its version number and ID alone cannot
    # distinguish two saves, and the builder's graph omits settings and variables.
    return workflow_revision(
        {
            "id": draft.id,
            "graph": draft.workflow_json,
            "settings": draft.workflow_configurations,
            "variables": draft.template_context_variables,
        }
    )
