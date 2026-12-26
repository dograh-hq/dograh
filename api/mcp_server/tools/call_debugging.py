"""MCP tools for debugging an agent's past calls.

`get_call_stats` answers "why are callers dropping" across many calls without
reading a transcript; `get_call` opens one call, a section at a time, so a
model can read the turn-by-turn event log, the variables, the settings the
call ran with, the carrier's view of it and its webhook deliveries.

Nothing here returns recording audio, signed URLs, credentials or raw server
logs, and phone numbers are masked unless the caller opts out on `get_call`.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from statistics import median
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException

from api.db import db_client
from api.db.workflow_run_client import MAX_CALL_STATS_ROWS
from api.mcp_server.auth import authenticate_mcp_request
from api.mcp_server.tools._call_views import (
    call_error,
    is_failed_call,
    one_line,
    parse_since,
    require_organization,
    run_failure_facts,
    scrub,
)
from api.mcp_server.tracing import traced_tool
from api.services.authz.permissions import Perm
from api.services.content_access import record_access
from api.services.workflow.agent_settings import describe_call_settings
from api.services.workflow.run_usage_response import format_public_cost_info
from api.utils.recording_artifacts import has_recording_track

CALL_SECTIONS = (
    "summary",
    "timeline",
    "variables",
    "settings",
    "telephony",
    "webhooks",
)
MAX_TIMELINE_PAGE = 200
MAX_TOP_ERRORS = 10
# A tool result longer than this is not parsed to look for an error status.
MAX_PARSED_RESULT_LENGTH = 20_000
MAX_END_NODES = 20

_USER_TRANSCRIPTION = "rtf-user-transcription"
_BOT_TEXT = "rtf-bot-text"
_FUNCTION_CALL_START = "rtf-function-call-start"
_FUNCTION_CALL_END = "rtf-function-call-end"
_TTFB_METRIC = "rtf-ttfb-metric"
_LATENCY_MEASURED = "rtf-latency-measured"
_NODE_TRANSITION = "rtf-node-transition"
_PIPELINE_ERROR = "rtf-pipeline-error"

# What makes two error lines "the same error": the digits, masked numbers and
# ids that vary from call to call are folded away before counting.
_ERROR_VARIABLE_RE = re.compile(r"\+?[\d•]{4,}|\b[0-9a-f]{12,}\b", re.IGNORECASE)

# Hang-up / failure detail worth keeping from a provider's raw status callback.
# The callbacks are stored whole, account ids and both parties' numbers
# included, so everything not named here is dropped.
_TELEPHONY_CAUSE_KEYS = frozenset(
    {
        "hangup_cause",
        "hangupcause",
        "hangupcausecode",
        "hangupcausename",
        "hangup_source",
        "hangupsource",
        "sip_hangup_cause",
        "sipresponsecode",
        "sip_code",
        "errorcode",
        "error_code",
        "errormessage",
        "error_message",
        "cause",
        "cause_txt",
        "reason",
        "disconnect_reason",
        "answeredby",
        "answered_by",
    }
)


@traced_tool
async def get_call_stats(workflow_id: int, since: str | None = None) -> dict:
    """Summarise how an agent's calls ended, without reading transcripts.

    Use this first to answer "why are callers dropping": it counts completed
    voice calls by disposition and by the mechanism that ended them, how many
    failed, the median duration, the most common errors, and the node calls
    ended on. Then open a few examples with get_call.

    Returns `{"total_calls", "analysed_calls", "failed_calls",
    "median_duration_seconds", "by_disposition": [{"disposition", "count"}],
    "by_call_status": [{"call_status", "count"}], "top_errors": [{"error",
    "count", "example_call_id"}], "ended_at_node": [{"node", "count",
    "failed"}], "notes": [str]}`. `by_call_status` is what ended the call
    (user_hangup, end_call, user_idle_max_duration_exceeded, pipeline_error,
    no-answer, ...). `ended_at_node` is empty, with a note saying so, when no
    call recorded the node it ended on.

    Args:
        workflow_id: The workflow (agent) ID to analyse.
        since: Only calls created at or after this ISO date or datetime,
            e.g. "2026-01-31" (UTC when no offset). Omit for all calls.
    """
    user = await authenticate_mcp_request(Perm.CALLS_READ)
    organization_id = require_organization(user)
    since_at = parse_since(since)

    workflow = await db_client.get_workflow(
        workflow_id, organization_id=organization_id
    )
    if not workflow:
        raise HTTPException(status_code=404, detail=f"Agent {workflow_id} not found")

    outcomes = await db_client.get_voice_run_outcomes_for_workflow(
        workflow_id=workflow_id,
        organization_id=organization_id,
        since=since_at,
    )
    rows = outcomes["rows"]
    notes: list[str] = []
    if outcomes["total"] > len(rows):
        notes.append(
            f"Statistics cover the newest {len(rows)} of {outcomes['total']} "
            f"calls (limit {MAX_CALL_STATS_ROWS}); pass a later `since` to "
            f"narrow the window."
        )

    dispositions = Counter(row["disposition"] or "unknown" for row in rows)
    statuses = Counter(row["call_status"] or "unknown" for row in rows)
    durations = [
        row["duration_seconds"] for row in rows if row["duration_seconds"] is not None
    ]

    failed_rows = [row for row in rows if is_failed_call(row)]
    error_counts: Counter[str] = Counter()
    error_examples: dict[str, tuple[str, int]] = {}
    for row in failed_rows:
        message = call_error(row)
        if not message:
            continue
        key = _ERROR_VARIABLE_RE.sub("#", message.lower())
        error_counts[key] += 1
        error_examples.setdefault(key, (message, row["id"]))

    end_nodes: Counter[str] = Counter()
    failed_end_nodes: Counter[str] = Counter()
    for row in rows:
        node = row["end_node"] or row["last_new_node"]
        if not node:
            continue
        end_nodes[node] += 1
        if is_failed_call(row):
            failed_end_nodes[node] += 1
    if rows and not end_nodes:
        notes.append(
            "No call in this window recorded the node it ended on: calls that "
            "were rejected or not answered never reach the agent, and older "
            "calls have no per-event node in their log."
        )
    elif end_nodes and sum(end_nodes.values()) < len(rows):
        notes.append(
            f"{len(rows) - sum(end_nodes.values())} call(s) recorded no node: "
            f"they ended before the agent started (rejected or not answered)."
        )
    if not rows:
        notes.append("No completed voice calls match this window.")

    return {
        "workflow_id": workflow_id,
        "since": since_at.isoformat() if since_at else None,
        "total_calls": outcomes["total"],
        "analysed_calls": len(rows),
        "failed_calls": len(failed_rows),
        "median_duration_seconds": (round(median(durations), 1) if durations else None),
        "by_disposition": [
            {"disposition": name, "count": count}
            for name, count in dispositions.most_common()
        ],
        "by_call_status": [
            {"call_status": name, "count": count}
            for name, count in statuses.most_common()
        ],
        "top_errors": [
            {
                "error": error_examples[key][0],
                "count": count,
                "example_call_id": error_examples[key][1],
            }
            for key, count in error_counts.most_common(MAX_TOP_ERRORS)
        ],
        "ended_at_node": [
            {"node": node, "count": count, "failed": failed_end_nodes[node]}
            for node, count in end_nodes.most_common(MAX_END_NODES)
        ],
        "notes": notes,
    }


@traced_tool(sensitive=True)
async def get_call(
    call_id: int,
    workflow_id: int | None = None,
    sections: list[str] | None = None,
    offset: int = 0,
    limit: int = 50,
    mask_phone_numbers: bool = True,
) -> dict:
    """Read one call, a section at a time.

    Returns `{"call_id": int, "workflow_id": int, <section>: ...}` with one
    key per requested section:

    - summary: created_at, call_type, direction, mode, duration_seconds,
      disposition, call_status, error, cost, agent_version, has_transcript,
      has_recording.
    - timeline: `{"events": [...], "total", "offset", "next_offset"}`. Events
      are in call order, each with `type` (user, agent, node_transition,
      tool_call, latency, error), `turn`, `at` and `node`. A tool_call has
      `tool`, `arguments`, `status` (completed, failed, no_result) and
      `result`; a latency event has `response_seconds` and `ttfb_seconds` per
      stage. Page with offset/limit; `next_offset` is null on the last page.
    - variables: `{"in": initial context, "out": gathered context}`.
    - settings: the model, voice and speech settings the call ran with.
    - telephony: provider, carrier call id, status callbacks, hang-up cause.
    - webhooks: delivery status per webhook (target host, status code,
      attempts, last error, timestamps).

    Phone numbers are masked (`+91••••••••21`) and long values are cut with a
    "[truncated, N more characters]" marker.

    Args:
        call_id: The call id from list_calls.
        workflow_id: The agent the call must belong to. A call that belongs
            to another agent is a 404.
        sections: Any of summary, timeline, variables, settings, telephony,
            webhooks. Defaults to ["summary"].
        offset: First timeline event to return (default 0).
        limit: Timeline events per page (default 50, max 200).
        mask_phone_numbers: Set false to see full phone numbers. Only do this
            when the user asked for the number itself.
    """
    user = await authenticate_mcp_request(Perm.CALLS_CONTENT_READ)
    organization_id = require_organization(user)

    if isinstance(sections, str):
        sections = [sections]
    requested = list(dict.fromkeys(sections or ["summary"]))
    unknown = [name for name in requested if name not in CALL_SECTIONS]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unknown section(s) {unknown}. Allowed sections: "
                f"{', '.join(CALL_SECTIONS)}"
            ),
        )
    if offset < 0:
        raise HTTPException(status_code=422, detail="offset must be 0 or greater")

    run = await db_client.get_workflow_run(
        run_id=call_id, organization_id=organization_id
    )
    if not run:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")
    if workflow_id is not None and run.workflow_id != workflow_id:
        raise HTTPException(
            status_code=404, detail=f"Call {call_id} not found for this agent"
        )

    await record_access(user, "workflow_run", [call_id])
    builders = {
        "summary": lambda: _summary(run),
        "timeline": lambda: _timeline_page(run, offset, limit),
        "variables": lambda: _variables(run),
        "settings": lambda: _settings(run),
        "telephony": lambda: _telephony(run),
    }
    result: dict[str, Any] = {}
    for name in requested:
        if name == "webhooks":
            result[name] = await _webhooks(run, organization_id)
        else:
            result[name] = builders[name]()

    # One pass over everything a section produced: no section can forget to
    # mask a number or bound a string.
    result = scrub(result, mask_phones=mask_phone_numbers)
    return {"call_id": run.id, "workflow_id": run.workflow_id, **result}


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _summary(run: Any) -> dict:
    gathered_context = run.gathered_context or {}
    initial_context = run.initial_context or {}
    usage_info = run.usage_info or {}
    cost = format_public_cost_info(run.cost_info, usage_info) or {}
    definition = getattr(run, "definition", None)
    return {
        "created_at": _iso(run.created_at),
        "call_type": run.call_type,
        "direction": initial_context.get("direction"),
        "mode": run.mode,
        "is_completed": bool(run.is_completed),
        "duration_seconds": usage_info.get("call_duration_seconds"),
        "disposition": gathered_context.get("mapped_call_disposition"),
        "call_status": gathered_context.get("call_status"),
        "error": call_error(run_failure_facts(run)),
        "cost": (
            {"dograh_token_usage": cost["dograh_token_usage"]}
            if "dograh_token_usage" in cost
            else None
        ),
        "agent_version": getattr(definition, "version_number", None),
        "has_transcript": bool(run.transcript_url),
        "has_recording": bool(
            run.recording_url
            or has_recording_track(run.extra, "user")
            or has_recording_track(run.extra, "bot")
        ),
    }


def _variables(run: Any) -> dict:
    return {
        "in": dict(run.initial_context or {}),
        "out": dict(run.gathered_context or {}),
    }


def _settings(run: Any) -> dict:
    notes: list[str] = []
    snapshot = run.model_configuration_snapshot
    services = None
    mode = None
    fallbacks: list[dict] = []
    if isinstance(snapshot, dict) and snapshot.get("services"):
        mode = snapshot.get("mode")
        # The snapshot never holds credentials; connection settings (endpoints,
        # regions, project ids) are infrastructure detail and are left out.
        services = {
            role: {"provider": service.get("provider"), **service.get("settings", {})}
            for role, service in snapshot["services"].items()
            if isinstance(service, dict)
        }
        for rule in (snapshot.get("llm_fallback") or {}).get("rules", []):
            target = rule.get("target") or {}
            fallbacks.append(
                {"provider": target.get("provider"), **target.get("settings", {})}
            )
    else:
        notes.append(
            "This call has no recorded model snapshot: it either predates "
            "snapshots or was rejected before its models were resolved."
        )

    definition = getattr(run, "definition", None)
    if definition is None:
        notes.append("This call is not bound to an agent version.")
    return {
        "agent_version": getattr(definition, "version_number", None),
        "mode": mode,
        "services": services,
        "llm_fallback": fallbacks,
        "call_settings": describe_call_settings(
            getattr(definition, "workflow_configurations", None)
        ),
        "notes": notes,
    }


def _cause_fields(value: Any, depth: int = 0) -> dict:
    """Hang-up detail from one raw provider callback, wherever it is nested."""
    found: dict[str, Any] = {}
    if not isinstance(value, dict) or depth > 4:
        return found
    for key, item in value.items():
        if isinstance(item, dict):
            for nested_key, nested in _cause_fields(item, depth + 1).items():
                found.setdefault(nested_key, nested)
        elif (
            str(key).lower() in _TELEPHONY_CAUSE_KEYS
            and isinstance(item, (str, int, float))
            and item != ""
        ):
            found.setdefault(str(key), item)
    return found


def _telephony(run: Any) -> dict:
    gathered_context = run.gathered_context or {}
    initial_context = run.initial_context or {}
    callbacks = (run.logs or {}).get("telephony_status_callbacks") or []
    status_callbacks = []
    hangup_cause = None
    for callback in callbacks:
        if not isinstance(callback, dict):
            continue
        entry = {
            "status": callback.get("status"),
            "timestamp": callback.get("timestamp"),
            "duration": callback.get("duration"),
        }
        causes = _cause_fields(
            {
                key: value
                for key, value in callback.items()
                if key not in ("status", "timestamp", "duration", "call_id")
            }
        )
        entry.update(causes)
        status_callbacks.append(entry)
        for key, value in causes.items():
            if "hangup" in key.lower() or key.lower() in ("cause", "cause_txt"):
                hangup_cause = value

    notes: list[str] = []
    if not status_callbacks:
        notes.append(
            "No provider status callbacks are recorded for this call (browser "
            "and test calls have none)."
        )
    elif hangup_cause is None:
        notes.append("The provider did not report a hang-up cause for this call.")
    return {
        "provider": gathered_context.get("provider") or initial_context.get("provider"),
        "provider_call_id": gathered_context.get("call_id"),
        "call_status": gathered_context.get("call_status"),
        "hangup_cause": hangup_cause,
        "sip_code": gathered_context.get("telephony_sip_code"),
        "carrier_error_code": gathered_context.get("telephony_error_code"),
        "status_callbacks": status_callbacks,
        "notes": notes,
    }


async def _webhooks(run: Any, organization_id: int) -> dict:
    deliveries = await db_client.list_webhook_deliveries_for_run(
        workflow_run_id=run.id, organization_id=organization_id
    )
    return {
        "deliveries": [
            {
                "name": delivery["webhook_name"],
                # Host only: the path and query of a webhook URL often carry
                # the receiver's secret.
                "target_host": urlparse(delivery["endpoint_url"] or "").hostname,
                "method": delivery["http_method"],
                "status": delivery["status"],
                "status_code": delivery["last_status_code"],
                "attempt_count": delivery["attempt_count"],
                "max_attempts": delivery["max_attempts"],
                "last_error": (
                    one_line(delivery["last_error"]) if delivery["last_error"] else None
                ),
                "next_attempt_at": _iso(delivery["scheduled_for"]),
                "created_at": _iso(delivery["created_at"]),
                "updated_at": _iso(delivery["updated_at"]),
            }
            for delivery in deliveries
        ],
        "notes": (
            [] if deliveries else ["No webhook deliveries were queued for this call."]
        ),
    }


# ---------------------------------------------------------------------------
# Timeline
# ---------------------------------------------------------------------------


def _timeline_page(run: Any, offset: int, limit: int) -> dict:
    limit = max(1, min(limit, MAX_TIMELINE_PAGE))
    events = build_timeline((run.logs or {}).get("realtime_feedback_events") or [])
    page = events[offset : offset + limit]
    next_offset = offset + len(page)
    return {
        "events": page,
        "total": len(events),
        "offset": offset,
        "next_offset": next_offset if next_offset < len(events) else None,
        "notes": (
            []
            if events
            else [
                "No event log was recorded for this call (it may not have connected)."
            ]
        ),
    }


def _tool_status(result: Any) -> str:
    """Whether a logged tool result reports a failure.

    Results are stored as ``str(result)``, so a dict arrives as JSON or as a
    Python literal. Anything unparseable is taken at face value as a result.
    """
    parsed = result
    if isinstance(result, str) and len(result) <= MAX_PARSED_RESULT_LENGTH:
        for parse in (json.loads, ast.literal_eval):
            try:
                parsed = parse(result)
                break
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                continue
    if isinstance(parsed, dict) and (
        str(parsed.get("status", "")).lower() in ("error", "failed", "failure")
        or parsed.get("error")
    ):
        return "failed"
    return "completed"


def _compact(entry: dict) -> dict:
    return {key: value for key, value in entry.items() if value is not None}


def build_timeline(events: list) -> list[dict]:
    """Turn a run's persisted event log into a readable, ordered timeline.

    A tool call's start and end events become one entry carrying its status,
    and a run of per-stage timing events folds into one latency entry, so the
    result reads as a conversation rather than as a metrics stream.
    """
    timeline: list[dict] = []
    open_tool_calls: dict[Any, dict] = {}

    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        payload = event.get("payload") or {}
        base = {
            "turn": event.get("turn"),
            "at": event.get("timestamp") or payload.get("timestamp"),
            "node": event.get("node_name"),
        }

        if kind == _USER_TRANSCRIPTION:
            if payload.get("final") is False:
                continue
            timeline.append({"type": "user", **base, "text": payload.get("text", "")})
        elif kind == _BOT_TEXT:
            timeline.append(
                {
                    "type": "agent",
                    **base,
                    "text": payload.get("text", ""),
                    "interrupted": True if payload.get("interrupted") else None,
                }
            )
        elif kind == _NODE_TRANSITION:
            timeline.append(
                {
                    "type": "node_transition",
                    **base,
                    "from_node": payload.get("previous_node_name"),
                    "to_node": payload.get("node_name"),
                }
            )
        elif kind == _FUNCTION_CALL_START:
            entry = {
                "type": "tool_call",
                **base,
                "tool": payload.get("function_name"),
                "arguments": payload.get("arguments"),
                # Replaced when the matching end event arrives; a call that
                # was cut off mid-tool keeps this.
                "status": "no_result",
            }
            open_tool_calls[payload.get("tool_call_id")] = entry
            timeline.append(entry)
        elif kind == _FUNCTION_CALL_END:
            entry = open_tool_calls.pop(payload.get("tool_call_id"), None)
            if entry is None:
                entry = {
                    "type": "tool_call",
                    **base,
                    "tool": payload.get("function_name"),
                }
                timeline.append(entry)
            entry["status"] = _tool_status(payload.get("result"))
            entry["result"] = payload.get("result")
        elif kind in (_TTFB_METRIC, _LATENCY_MEASURED):
            # Consecutive measurements of one turn describe one response. A
            # tool call in between starts a new one, for the follow-up request.
            entry = timeline[-1] if timeline else None
            if (
                entry is None
                or entry["type"] != "latency"
                or entry.get("turn") != event.get("turn")
            ):
                entry = {"type": "latency", **base}
                timeline.append(entry)
            if kind == _LATENCY_MEASURED:
                entry["response_seconds"] = _rounded(payload.get("latency_seconds"))
            else:
                # Events without `kind` predate STT/TTS forwarding and are LLM
                # measurements. A stage measured twice keeps the slower value.
                stage = payload.get("kind") or "llm"
                value = _rounded(payload.get("ttfb_seconds"))
                stages = entry.setdefault("ttfb_seconds", {})
                if value is not None and value >= stages.get(stage, 0):
                    stages[stage] = value
        elif kind == _PIPELINE_ERROR:
            timeline.append(
                {
                    "type": "error",
                    **base,
                    "message": one_line(payload.get("error") or "Unknown error"),
                    "fatal": bool(payload.get("fatal")),
                    "source": payload.get("processor"),
                }
            )

    return [_compact(entry) for entry in timeline]


def _rounded(value: Any) -> float | None:
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None
