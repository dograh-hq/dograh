"""Builder tracing through Dograh's existing OpenTelemetry exporter.

One trace per user turn: the message that starts a turn opens the trace, and
the answers, approvals and worker recoveries that finish it join the same trace.
One scoped Langfuse session spans a conversation. The context is server-owned
and never reconstructed from browser headers or model arguments.
"""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from fastapi import HTTPException
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanContext,
    Status,
    StatusCode,
    TraceFlags,
)
from pipecat.utils.run_context import org_id_var

from api.services.observability.trace_payloads import trace_json

_TRACER = trace.get_tracer("dograh.workflow_builder")


@dataclass(frozen=True)
class BuilderTrace:
    parent: Context
    metadata: dict[str, str]
    # Summed over the model calls of this run; written as separate fields so
    # they are not cut off inside a metadata blob.
    usage: dict[str, int] = field(default_factory=dict)
    tool_errors: dict[str, int] = field(default_factory=dict)

    def attributes(self) -> dict:
        return {
            "session.id": self.metadata["builder_session_id"],
            "user.id": self.metadata["dograh_user_id"],
            "langfuse.trace.tags": ["workflow_builder"],
            "langfuse.trace.public": False,
            **{
                f"langfuse.observation.metadata.{key}": value
                for key, value in self.metadata.items()
            },
        }


current_builder_trace: ContextVar[BuilderTrace | None] = ContextVar(
    "current_builder_trace", default=None
)


# Set while a tool that returns call data runs, so its output stays out of traces.
sensitive_tool_output: ContextVar[bool] = ContextVar(
    "builder_sensitive_tool_output", default=False
)


def builder_trace_metadata() -> dict[str, str]:
    current = current_builder_trace.get()
    return dict(current.metadata) if current else {}


def record_usage(usage: dict | None) -> None:
    """Add one model call's token counts to the current run."""
    current = current_builder_trace.get()
    if current is None or not isinstance(usage, dict):
        return
    details = usage.get("prompt_tokens_details") or {}
    counts = {
        "model_calls": 1,
        "prompt_tokens": usage.get("prompt_tokens") or 0,
        "completion_tokens": usage.get("completion_tokens") or 0,
        "cached_tokens": details.get("cached_tokens")
        or usage.get("cache_read_input_tokens")
        or 0,
        "cache_write_tokens": details.get("cache_write_tokens")
        or usage.get("cache_creation_input_tokens")
        or 0,
    }
    for key, value in counts.items():
        if isinstance(value, int):
            current.usage[key] = current.usage.get(key, 0) + value


def record_tool_error(kind: str | None, code: str | None) -> None:
    current = current_builder_trace.get()
    if current is None or not kind:
        return
    key = f"{kind}:{code or 'unknown'}"
    current.tool_errors[key] = current.tool_errors.get(key, 0) + 1


def trace_parent(span) -> str:
    """A W3C traceparent for the span that opened a turn, stored with the conversation."""
    context = span.get_span_context()
    return f"00-{context.trace_id:032x}-{context.span_id:016x}-01"


def _parent_context(traceparent: str | None) -> Context:
    try:
        _, trace_id, span_id, _ = (traceparent or "").split("-")
        parent = SpanContext(
            trace_id=int(trace_id, 16),
            span_id=int(span_id, 16),
            is_remote=True,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )
    except ValueError:
        return Context()
    if not parent.is_valid:
        return Context()
    return trace.set_span_in_context(NonRecordingSpan(parent), Context())


def trace_error(span, message: str, *, rejected: bool = False) -> None:
    if not rejected:
        span.set_status(Status(StatusCode.ERROR, message))
    span.set_attribute("langfuse.observation.level", "WARNING" if rejected else "ERROR")
    span.set_attribute("langfuse.observation.status_message", message)
    span.set_attribute("builder.outcome", "rejected" if rejected else "error")
    span.set_attribute(
        "langfuse.observation.output",
        trace_json(
            {"outcome": "rejected" if rejected else "error", "message": message}
        ),
    )


@contextmanager
def builder_trace(
    *,
    user,
    session_id,
    operation: str,
    input: dict,
    request_id=None,
    parent: str | None = None,
):
    """Open a span. ``parent`` joins the trace of the turn this run continues."""
    metadata = {
        "usage_context": "workflow_builder",
        "dograh_organization_id": str(user.selected_organization_id),
        "dograh_user_id": str(user.id),
        "builder_session_id": (
            f"workflow-builder:{user.selected_organization_id}:{user.id}:{session_id}"
        ),
    }
    if request_id is not None:
        metadata["builder_turn_id"] = str(request_id)
    org_token = org_id_var.set(str(user.selected_organization_id))
    try:
        with _TRACER.start_as_current_span(
            f"workflow_builder.{operation}",
            context=_parent_context(parent),
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            scope = BuilderTrace(trace.set_span_in_context(span, Context()), metadata)
            span.set_attributes(scope.attributes())
            span.set_attribute("langfuse.trace.name", f"workflow_builder.{operation}")
            span.set_attribute("langfuse.observation.input", trace_json(input))
            token = current_builder_trace.set(scope)
            try:
                yield span
            except (asyncio.CancelledError, GeneratorExit):
                span.set_attribute("builder.outcome", "cancelled")
                span.set_attribute("langfuse.observation.level", "WARNING")
                span.set_attribute(
                    "langfuse.observation.status_message", "Builder disconnected"
                )
                raise
            except HTTPException as exc:
                trace_error(
                    span, str(exc.detail), rejected=400 <= exc.status_code < 500
                )
                span.set_attribute("builder.status_code", exc.status_code)
                raise
            except Exception as exc:
                # Never attach raw upstream bodies, credentials, or exception chains.
                trace_error(span, f"Builder {operation} failed ({type(exc).__name__})")
                raise
            finally:
                # Also for a turn that was stopped or failed: the model calls
                # it made were paid for and belong on its trace.
                for key, value in scope.usage.items():
                    span.set_attribute(f"builder.usage.{key}", value)
                if scope.tool_errors:
                    span.set_attribute(
                        "builder.tool_errors", trace_json(scope.tool_errors)
                    )
                current_builder_trace.reset(token)
    finally:
        org_id_var.reset(org_token)


def record_turn_event(span, event: dict) -> None:
    if event["type"] == "error":
        trace_error(
            span, event["message"], rejected=400 <= event.get("status_code", 500) < 500
        )
        for key in ("error_code", "status_code", "upstream_status_code", "retryable"):
            if event.get(key) is not None:
                span.set_attribute(f"builder.{key}", event[key])
    elif event["type"] == "session":
        state = event["session"]
        pending = state.get("pending", [])
        questions = [item for item in pending if item["kind"] == "questions"]
        approvals = [item for item in pending if item["kind"] == "plan_approval"]
        proposal = state.get("proposal")
        outcome = (
            "waiting_for_answers"
            if questions
            else (
                "waiting_for_approval"
                if approvals or any(item["kind"] == "approval" for item in pending)
                else (
                    "running"
                    if state.get("can_continue")
                    else "proposed"
                    if proposal
                    else "completed"
                )
            )
        )
        span.set_attribute("builder.outcome", outcome)
        if state.get("holder"):
            span.set_attribute("builder.holder", state["holder"])
        if state.get("mode"):
            span.set_attribute("builder.mode", state["mode"])
        span.set_attribute("builder.loaded_packs", state.get("loaded_packs") or [])
        if state.get("receipts"):
            span.set_attribute("builder.receipts", trace_json(state["receipts"]))
        # Only what was said after the user's latest message is this turn's
        # reply. A turn that stops at a card has no reply yet.
        messages = state["messages"]
        last_user = max(
            (i for i, m in enumerate(messages) if m["role"] == "user"), default=-1
        )
        reply = next(
            (
                m["content"]
                for m in reversed(messages[last_user + 1 :])
                if m["role"] == "assistant" and m.get("content")
            ),
            None,
        )
        output = trace_json(
            {
                "outcome": outcome,
                "message": reply,
                "questions": questions,
                "plan_approvals": approvals,
                "approvals": [item for item in pending if item["kind"] == "approval"],
                "proposal": (
                    {k: proposal[k] for k in ("name", "summary")} if proposal else None
                ),
                "checkpoint": state.get("checkpoint"),
            }
        )
        span.set_attribute("langfuse.observation.output", output)
        # A turn can span several runs; the latest run states its outcome.
        span.set_attribute("langfuse.trace.output", output)
