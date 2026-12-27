"""Shared rules for merging externally supplied workflow-run context."""

from collections.abc import Mapping
from typing import Any

from api.services.managed_model_services import MPS_CORRELATION_ID_CONTEXT_KEY
from api.services.workflow.template_variables import CAMPAIGN_SUPPLIED_VARIABLES
from api.utils.campaign_context import CampaignColumns, CampaignContext

# These values describe or authorize the run itself. External context may add
# prompt variables, but it must never supply or replace run-owned metadata.
RESERVED_INITIAL_CONTEXT_KEYS = frozenset(
    {
        "workflow_run_id",
        "call_id",
        "provider",
        "runtime_configuration",
        "model_overrides",
        "model_configuration_snapshot",
        "model_configuration_overrides",
        MPS_CORRELATION_ID_CONTEXT_KEY,
    }
)

GREETING_OVERRIDE_CONTEXT_KEY = "greeting_override"


# These are added by dispatch or the retry scheduler, not customer columns.
RUN_OWNED_FIELDS = (
    RESERVED_INITIAL_CONTEXT_KEYS
    | CAMPAIGN_SUPPLIED_VARIABLES
    | {
        "telephony_configuration_id",
        "direction",
        "is_retry",
        "retry_attempt",
        "retry_reason",
        GREETING_OVERRIDE_CONTEXT_KEY,
        "initial_context",
        "gathered_context",
    }
)


def run_template_context(run) -> dict:
    """Create one lookup for this run, before merging any request or fetch values."""
    initial = run.initial_context or {}
    if not getattr(run, "campaign_id", None):
        return dict(initial)
    columns = CampaignColumns(key for key in initial if key not in RUN_OWNED_FIELDS)
    return CampaignContext(initial, columns)


def merge_external_initial_context(
    initial_context: Mapping[str, Any] | None,
    external_context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge external variables without accepting reserved run-owned keys."""
    merged = (
        initial_context.copy()
        if type(initial_context) is CampaignContext
        else dict(initial_context or {})
    )
    if not external_context:
        return merged

    merged.update(
        {
            key: value
            for key, value in external_context.items()
            if key not in RESERVED_INITIAL_CONTEXT_KEYS
        }
    )
    return merged
