"""Strip call content from a run for members who may only see call metadata.

``calls.read`` lets a member see that a call happened: when, how long, what it
cost, who was called and how it ended. What was *said*, and anything derived
from it, needs ``calls.content.read``: transcripts, recordings, extracted
variables, tool results, logs and traces.

Every endpoint that returns a workflow run goes through ``redact_run`` /
``redact_runs``. The context dictionaries are filtered with allow-lists, so a
new key added to a run is hidden from metadata-only members until someone
decides it is safe to show.
"""

from typing import Any, TypeVar

from pydantic import BaseModel

from api.services.authz.context import AuthContext
from api.services.pipecat.tracing_config import is_org_trace_url

T = TypeVar("T")

# Removed outright. The public artifact links and the token behind them are
# included: holding one is as good as holding the transcript.
CONTENT_FIELDS = (
    "transcript_url",
    "recording_url",
    "user_recording_url",
    "bot_recording_url",
    "transcript_public_url",
    "recording_public_url",
    "user_recording_public_url",
    "bot_recording_public_url",
    "public_access_token",
    "langfuse_trace_url",
    "logs",
    "annotations",
)

# How the call ended and how it was routed: outcomes, not conversation.
GATHERED_CONTEXT_METADATA_KEYS = frozenset(
    {
        "call_disposition",
        "mapped_call_disposition",
        "call_status",
        "call_tags",
        "call_id",
        "sip_call_id",
        "telephony_sip_code",
        "telephony_error_code",
        "external_pbx_transferred",
        "customer_phone_number",
    }
)

# Who was called and how. Everything else in the initial context is
# caller-supplied template data (names, account details) and counts as content.
INITIAL_CONTEXT_METADATA_KEYS = frozenset(
    {
        "phone_number",
        "caller_number",
        "called_number",
        "direction",
        "provider",
        "telephony_configuration_id",
        "from_phone_number_id",
    }
)


def _filter(value: Any, allowed: frozenset[str]) -> Any:
    if not isinstance(value, dict):
        return None
    return {key: item for key, item in value.items() if key in allowed}


def _redacted_fields(get, context: AuthContext) -> dict[str, Any]:
    """Replacement values for the content fields a run actually has."""
    updates: dict[str, Any] = {}
    if context.can_read_call_content:
        # Never use the persisted URL as a link without checking its destination.
        gathered = get("gathered_context")
        if get("langfuse_trace_url") is not None:
            updates["langfuse_trace_url"] = None
        if isinstance(gathered, dict) and "trace_url" in gathered:
            if is_org_trace_url(context.organization_id, gathered["trace_url"]):
                updates["langfuse_trace_url"] = gathered["trace_url"]
            else:
                visible = gathered.copy()
                del visible["trace_url"]
                updates["gathered_context"] = visible
        return updates

    for field in CONTENT_FIELDS:
        if get(field) is not None:
            updates[field] = None
    for field, allowed in (
        ("gathered_context", GATHERED_CONTEXT_METADATA_KEYS),
        ("initial_context", INITIAL_CONTEXT_METADATA_KEYS),
    ):
        value = get(field)
        if value is not None:
            updates[field] = _filter(value, allowed)
    return updates


def redact_run(run: T, context: AuthContext) -> T:
    """Return ``run`` as the caller may see it. Accepts a dict or a pydantic model."""
    if run is None:
        return run
    if isinstance(run, BaseModel):
        updates = _redacted_fields(lambda field: getattr(run, field, None), context)
        return run.model_copy(update=updates) if updates else run
    if isinstance(run, dict):
        updates = _redacted_fields(run.get, context)
        return {**run, **updates} if updates else run
    raise TypeError(f"Cannot redact call content from {type(run).__name__}")


def redact_runs(runs: list[T], context: AuthContext) -> list[T]:
    return [redact_run(run, context) for run in runs]
