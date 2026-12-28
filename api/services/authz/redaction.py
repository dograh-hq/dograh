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
from api.services.pipecat.tracing_config import filter_trace_url, get_org_trace_prefix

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


def _field(run, name: str) -> Any:
    if isinstance(run, BaseModel):
        return getattr(run, name, None)
    return run.get(name)


def _redacted_fields(run) -> dict[str, Any]:
    """Replacement values for the content fields a run actually has."""
    updates: dict[str, Any] = {}
    for field in CONTENT_FIELDS:
        if _field(run, field) is not None:
            updates[field] = None
    # Only the source is routing metadata. The publisher's free-text label
    # and all other annotations remain private to call-content readers.
    annotations = _field(run, "annotations")
    embed = annotations.get("embed") if isinstance(annotations, dict) else None
    if isinstance(embed, dict) and embed.get("source") == "share_link":
        updates["annotations"] = {"embed": {"source": "share_link"}}
    for field, allowed in (
        ("gathered_context", GATHERED_CONTEXT_METADATA_KEYS),
        ("initial_context", INITIAL_CONTEXT_METADATA_KEYS),
    ):
        value = _field(run, field)
        if value is not None:
            updates[field] = _filter(value, allowed)
    return updates


def _with_updates(run: T, updates: dict) -> T:
    if isinstance(run, BaseModel):
        return run.model_copy(update=updates)
    return {**run, **updates}


def redact_run_fields(
    run: T, *, can_read_call_content: bool, trace_prefix: str | None = None
) -> T:
    """Apply the same field policy to a single run from its owning organization."""
    if not can_read_call_content:
        return _with_updates(run, _redacted_fields(run))
    gathered = _field(run, "gathered_context")
    if isinstance(gathered, dict) and "trace_url" in gathered:
        filtered = filter_trace_url(gathered, trace_prefix)
        if filtered is not gathered:
            return _with_updates(run, {"gathered_context": filtered})
    return run


async def redact_run(run: T, context: AuthContext) -> T:
    """Return a dict or response model with only the links the caller can see."""
    return (await redact_runs([run], context))[0]


async def redact_runs(runs: list[T], context: AuthContext) -> list[T]:
    """Look up the saved destination at most once per page, only for trace readers."""
    visible = []
    prefix = None
    for run in runs:
        if run is None:
            visible.append(run)
            continue
        if not isinstance(run, (BaseModel, dict)):
            raise TypeError(f"Cannot redact call content from {type(run).__name__}")

        gathered = _field(run, "gathered_context")
        if (
            prefix is None
            and context.can_read_call_content
            and isinstance(gathered, dict)
            and "trace_url" in gathered
        ):
            # Cache a missing destination for the rest of this response too.
            prefix = await get_org_trace_prefix(context.organization_id) or ""
        visible.append(
            redact_run_fields(
                run,
                can_read_call_content=context.can_read_call_content,
                trace_prefix=prefix,
            )
        )
    return visible
