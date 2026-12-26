"""MCP call tools against the test database: list_calls, get_call_stats, get_call.

Covers the filters added to list_calls, the per-section reads of get_call, the
ownership and organisation checks, phone masking and the redaction rules.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastmcp import Client

from api.db.models import OrganizationModel, UserModel
from api.mcp_server.auth import builder_mcp_user
from api.mcp_server.server import mcp
from api.mcp_server.tools import _call_views
from api.mcp_server.tools.call_debugging import (
    CALL_SECTIONS,
    build_timeline,
    get_call,
    get_call_stats,
)
from api.mcp_server.tools.call_history import get_call_transcript, list_calls

GRAPH = {
    "nodes": [
        {"id": "1", "type": "startCall", "data": {"name": "Greeting", "prompt": "Hi"}},
        {"id": "2", "type": "endCall", "data": {"name": "Wrap up", "prompt": "Bye"}},
    ],
    "edges": [{"id": "e1", "source": "1", "target": "2", "data": {"label": "End"}}],
}
CUSTOMER_NUMBER = "+919876543221"
MASKED_CUSTOMER_NUMBER = "+91••••••••21"

CONVERSATION_EVENTS = [
    {
        "type": "rtf-node-transition",
        "payload": {
            "node_id": "1",
            "node_name": "Greeting",
            "previous_node_id": None,
            "previous_node_name": None,
        },
        "timestamp": "2026-11-02T10:00:00.000+00:00",
        "node_id": "1",
        "node_name": "Greeting",
    },
    {
        "type": "rtf-bot-text",
        "payload": {"text": "Hello, how can I help?"},
        "timestamp": "2026-11-02T10:00:01.000+00:00",
        "turn": 1,
        "node_id": "1",
        "node_name": "Greeting",
    },
    {
        "type": "rtf-user-transcription",
        "payload": {"text": f"Call me back on {CUSTOMER_NUMBER}", "final": True},
        "timestamp": "2026-11-02T10:00:04.000+00:00",
        "turn": 2,
        "node_id": "1",
        "node_name": "Greeting",
    },
    {
        "type": "rtf-ttfb-metric",
        "payload": {"ttfb_seconds": 0.21, "processor": "STT", "kind": "stt"},
        "timestamp": "2026-11-02T10:00:04.100+00:00",
        "turn": 2,
        "node_name": "Greeting",
    },
    {
        "type": "rtf-ttfb-metric",
        "payload": {"ttfb_seconds": 0.62, "processor": "LLM", "kind": "llm"},
        "timestamp": "2026-11-02T10:00:04.700+00:00",
        "turn": 2,
        "node_name": "Greeting",
    },
    {
        "type": "rtf-latency-measured",
        "payload": {"latency_seconds": 1.2345},
        "timestamp": "2026-11-02T10:00:05.200+00:00",
        "turn": 2,
        "node_name": "Greeting",
    },
    {
        "type": "rtf-function-call-start",
        "payload": {
            "function_name": "book_callback",
            "tool_call_id": "call_1",
            "arguments": {"phone_number": CUSTOMER_NUMBER, "api_key": "sk-leaked"},
        },
        "timestamp": "2026-11-02T10:00:05.300+00:00",
        "turn": 2,
        "node_name": "Greeting",
    },
    {
        "type": "rtf-function-call-end",
        "payload": {
            "function_name": "book_callback",
            "tool_call_id": "call_1",
            "result": "{'status': 'error', 'error': 'CRM returned 500'}",
        },
        "timestamp": "2026-11-02T10:00:06.000+00:00",
        "turn": 2,
        "node_name": "Greeting",
    },
    {
        "type": "rtf-pipeline-error",
        "payload": {
            "error": "TTS connection closed: token=abc123secret",
            "fatal": True,
            "processor": "ElevenLabsTTSService#0",
        },
        "timestamp": "2026-11-02T10:00:07.000+00:00",
        "turn": 2,
        "node_id": "2",
        "node_name": "Wrap up",
    },
]


@pytest.fixture
async def world(db_session, async_session):
    """Two organisations; the first has two agents with a spread of calls."""
    organizations = []
    for name in ("call-tools-one", "call-tools-two"):
        organization = OrganizationModel(provider_id=f"org-{name}")
        async_session.add(organization)
        await async_session.flush()
        user = UserModel(
            provider_id=f"user-{name}", selected_organization_id=organization.id
        )
        async_session.add(user)
        await async_session.flush()
        organizations.append((organization, user))
    (org, user), (other_org, other_user) = organizations

    async def workflow_for(owner, organization, name):
        workflow = await db_session.create_workflow(
            name=name,
            workflow_definition=GRAPH,
            user_id=owner.id,
            organization_id=organization.id,
        )
        [published] = await db_session.get_workflow_versions(workflow.id)
        return workflow, published

    workflow, published = await workflow_for(user, org, "Support agent")
    sibling, sibling_published = await workflow_for(user, org, "Sales agent")
    foreign, foreign_published = await workflow_for(
        other_user, other_org, "Other org agent"
    )
    now = datetime.now(UTC)

    async def call(
        target,
        definition,
        *,
        owner=user,
        organization=org,
        mode="twilio",
        call_type="outbound",
        duration=None,
        context=None,
        logs=None,
        initial=None,
        completed=True,
        age_days=0,
        snapshot=None,
    ):
        run = await db_session.create_workflow_run(
            name="call",
            workflow_id=target.id,
            mode=mode,
            user_id=owner.id,
            call_type=_call_type(call_type),
            initial_context=initial or {},
            organization_id=organization.id,
            definition_id=definition.id,
        )
        run.usage_info = (
            {"call_duration_seconds": duration} if duration is not None else {}
        )
        run.gathered_context = context or {}
        run.logs = logs or {}
        run.is_completed = completed
        run.created_at = now - timedelta(days=age_days)
        run.model_configuration_snapshot = snapshot
        await async_session.flush()
        return run

    good = await call(
        workflow,
        published,
        duration=95,
        context={
            "mapped_call_disposition": "qualified",
            "call_disposition": "qualified",
            "call_status": "end_call",
            "customer_phone": CUSTOMER_NUMBER,
            "nodes_visited": ["Greeting", "Wrap up"],
        },
        initial={
            "phone_number": CUSTOMER_NUMBER,
            "direction": "outbound",
            "provider": "twilio",
        },
        logs={
            "realtime_feedback_events": CONVERSATION_EVENTS[:6],
            "telephony_status_callbacks": [
                {
                    "status": "completed",
                    "timestamp": "2026-11-02T10:02:00+00:00",
                    "call_id": "CA123",
                    "duration": "95",
                    "AccountSid": "AC-secret-account",
                    "From": "+15550001111",
                    "To": CUSTOMER_NUMBER,
                    "SipResponseCode": "200",
                    "nested": {"hangup_cause": "NORMAL_CLEARING"},
                }
            ],
        },
        snapshot={
            "version": 3,
            "mode": "pipeline",
            "services": {
                "llm": {
                    "provider_connection_uuid": "11111111-1111-4111-8111-111111111111",
                    "provider": "openai",
                    "connection_revision": 1,
                    "api_key_index": 0,
                    "connection_settings": {"base_url": "https://api.openai.com/v1"},
                    "settings": {"model": "gpt-4.1", "temperature": 0.1},
                },
                "tts": {
                    "provider_connection_uuid": "22222222-2222-4222-8222-222222222222",
                    "provider": "elevenlabs",
                    "connection_revision": 1,
                    "api_key_index": 0,
                    "connection_settings": {},
                    "settings": {"voice": "21m00Tcm4TlvDq8ikWAM", "speed": 1.0},
                },
            },
            "llm_fallback": None,
        },
    )
    short = await call(
        workflow,
        published,
        duration=8,
        call_type="inbound",
        context={
            "mapped_call_disposition": "user_hangup",
            "call_disposition": "user_hangup",
            "call_status": "user_hangup",
        },
        logs={"realtime_feedback_events": CONVERSATION_EVENTS[:3]},
        age_days=3,
    )
    # What mark_workflow_run_failed writes for a call rejected before it starts.
    rejected = await call(
        workflow,
        published,
        duration=0,
        context={
            "error": f"Failed to initiate call: HTTP 400 to {CUSTOMER_NUMBER} "
            "with api_key=sk-live-123456",
            "call_disposition": "error",
            "mapped_call_disposition": "error",
            "call_status": "error",
        },
        logs={
            "realtime_feedback_events": [
                {
                    "type": "rtf-pipeline-error",
                    "payload": {
                        "error": "Failed to initiate call",
                        "fatal": True,
                        "processor": "call_start",
                    },
                    "timestamp": "2026-11-01T09:00:00.000+00:00",
                    "turn": 0,
                }
            ]
        },
        age_days=1,
    )
    crashed = await call(
        workflow,
        published,
        duration=41,
        context={
            "mapped_call_disposition": "pipeline_error",
            "call_disposition": "pipeline_error",
            "call_status": "pipeline_error",
            "nodes_visited": ["Greeting", "Wrap up"],
        },
        logs={"realtime_feedback_events": CONVERSATION_EVENTS},
        age_days=2,
    )
    unanswered = await call(
        workflow,
        published,
        duration=0,
        context={
            "mapped_call_disposition": "no-answer",
            "call_disposition": "no-answer",
            "call_status": "no-answer",
            "telephony_sip_code": "480",
        },
        age_days=10,
    )
    await call(workflow, published, duration=60, completed=False)
    await call(workflow, published, mode="textchat", duration=70)
    sibling_call = await call(
        sibling,
        sibling_published,
        duration=50,
        context={"mapped_call_disposition": "qualified", "call_status": "end_call"},
    )
    foreign_call = await call(
        foreign,
        foreign_published,
        owner=other_user,
        organization=other_org,
        duration=120,
        context={"mapped_call_disposition": "qualified", "call_status": "end_call"},
    )
    return SimpleNamespace(
        user=user,
        other_user=other_user,
        workflow=workflow,
        sibling=sibling,
        foreign=foreign,
        published=published,
        good=good,
        short=short,
        rejected=rejected,
        crashed=crashed,
        unanswered=unanswered,
        sibling_call=sibling_call,
        foreign_call=foreign_call,
    )


def _call_type(value):
    from api.enums import CallType

    return CallType(value)


@pytest.fixture
def as_user(monkeypatch):
    """Authenticate the next tool calls as the given user."""

    def authenticate(user):
        mock = AsyncMock(return_value=user)
        for module in (
            "api.mcp_server.tools.call_history",
            "api.mcp_server.tools.call_debugging",
        ):
            monkeypatch.setattr(f"{module}.authenticate_mcp_request", mock)

    return authenticate


# ---------------------------------------------------------------------------
# list_calls
# ---------------------------------------------------------------------------


async def test_list_calls_defaults_still_return_long_completed_voice_calls(
    world, as_user
):
    as_user(world.user)

    calls = await list_calls(workflow_id=world.workflow.id)

    assert [call["id"] for call in calls] == [world.good.id, world.crashed.id]
    assert set(calls[0]) == {
        "id",
        "call_type",
        "duration_seconds",
        "disposition",
        "created_at",
        "error",
        "agent_version",
    }
    assert calls[0]["error"] is None
    assert calls[0]["agent_version"] == world.published.version_number == 1
    assert calls[0]["disposition"] == "qualified"


async def test_zero_minimum_duration_includes_rejected_and_unanswered_calls(
    world, as_user
):
    as_user(world.user)

    calls = await list_calls(
        workflow_id=world.workflow.id, min_duration_seconds=0, limit=50
    )

    by_id = {call["id"]: call for call in calls}
    assert set(by_id) == {
        world.good.id,
        world.short.id,
        world.rejected.id,
        world.crashed.id,
        world.unanswered.id,
    }
    assert by_id[world.rejected.id]["duration_seconds"] == 0
    # Not answered is an outcome, not a failure.
    assert by_id[world.unanswered.id]["error"] is None


async def test_failed_only_ignores_the_duration_floor_and_explains_each_failure(
    world, as_user
):
    as_user(world.user)

    calls = await list_calls(workflow_id=world.workflow.id, failed_only=True)

    assert [call["id"] for call in calls] == [world.rejected.id, world.crashed.id]
    rejected, crashed = calls
    assert rejected["error"].startswith("Failed to initiate call: HTTP 400 to ")
    assert MASKED_CUSTOMER_NUMBER in rejected["error"]
    assert CUSTOMER_NUMBER not in rejected["error"]
    assert "sk-live-123456" not in rejected["error"]
    assert "\n" not in rejected["error"]
    assert crashed["error"].startswith("TTS connection closed")
    assert "abc123secret" not in crashed["error"]


async def test_since_and_call_type_filters(world, as_user):
    as_user(world.user)
    since = (datetime.now(UTC) - timedelta(days=2, hours=12)).isoformat()

    recent = await list_calls(
        workflow_id=world.workflow.id, min_duration_seconds=0, since=since
    )
    inbound = await list_calls(
        workflow_id=world.workflow.id, min_duration_seconds=0, call_type="inbound"
    )
    by_date = await list_calls(
        workflow_id=world.workflow.id, min_duration_seconds=0, since="2020-01-01"
    )

    assert {call["id"] for call in recent} == {
        world.good.id,
        world.rejected.id,
        world.crashed.id,
    }
    assert [call["id"] for call in inbound] == [world.short.id]
    assert len(by_date) == 5


@pytest.mark.parametrize(
    "arguments, expected",
    [
        ({"since": "last tuesday"}, "since must be an ISO date or datetime"),
        ({"call_type": "sideways"}, "call_type must be one of"),
    ],
)
async def test_list_calls_rejects_bad_filters_with_what_to_change(
    world, as_user, arguments, expected
):
    as_user(world.user)

    with pytest.raises(HTTPException) as error:
        await list_calls(workflow_id=world.workflow.id, **arguments)

    assert error.value.status_code == 422
    assert expected in error.value.detail


async def test_list_calls_never_reads_another_organisations_agent(world, as_user):
    as_user(world.user)

    assert await list_calls(workflow_id=world.foreign.id, min_duration_seconds=0) == []


async def test_call_tools_refuse_a_user_without_an_organisation(world, as_user):
    as_user(SimpleNamespace(id=world.user.id, selected_organization_id=None))

    for tool in (
        lambda: list_calls(workflow_id=world.workflow.id),
        lambda: get_call(call_id=world.good.id),
        lambda: get_call_stats(workflow_id=world.workflow.id),
        lambda: get_call_transcript(call_id=world.good.id),
    ):
        with pytest.raises(HTTPException) as error:
            await tool()
        assert error.value.status_code == 403


# ---------------------------------------------------------------------------
# get_call_stats
# ---------------------------------------------------------------------------


async def test_call_stats_explain_drops_without_transcripts(world, as_user):
    as_user(world.user)

    stats = await get_call_stats(workflow_id=world.workflow.id)

    assert stats["total_calls"] == stats["analysed_calls"] == 5
    assert stats["failed_calls"] == 2
    assert stats["median_duration_seconds"] == 8
    assert {item["disposition"]: item["count"] for item in stats["by_disposition"]} == {
        "qualified": 1,
        "user_hangup": 1,
        "error": 1,
        "pipeline_error": 1,
        "no-answer": 1,
    }
    assert {item["call_status"]: item["count"] for item in stats["by_call_status"]}[
        "user_hangup"
    ] == 1
    errors = {item["example_call_id"]: item for item in stats["top_errors"]}
    assert set(errors) == {world.rejected.id, world.crashed.id}
    assert MASKED_CUSTOMER_NUMBER in errors[world.rejected.id]["error"]
    assert errors[world.crashed.id]["count"] == 1
    assert {item["node"]: item for item in stats["ended_at_node"]} == {
        "Greeting": {"node": "Greeting", "count": 2, "failed": 0},
        "Wrap up": {"node": "Wrap up", "count": 1, "failed": 1},
    }
    assert any("recorded no node" in note for note in stats["notes"])


async def test_call_stats_since_narrows_the_window_and_says_when_nodes_are_missing(
    world, as_user, async_session
):
    as_user(world.user)
    for run in (world.good, world.short, world.crashed):
        run.logs = {}
        run.gathered_context = {
            key: value
            for key, value in run.gathered_context.items()
            if key != "nodes_visited"
        }
    await async_session.flush()
    since = (datetime.now(UTC) - timedelta(days=1, hours=12)).isoformat()

    recent = await get_call_stats(workflow_id=world.workflow.id, since=since)
    everything = await get_call_stats(workflow_id=world.workflow.id)

    assert recent["total_calls"] == 2
    assert recent["since"] is not None
    assert everything["ended_at_node"] == []
    assert any("recorded the node" in note for note in everything["notes"])


async def test_call_stats_fall_back_to_the_last_node_the_call_reached(
    world, as_user, async_session
):
    as_user(world.user)
    world.short.logs = {}
    world.short.gathered_context = {
        **world.short.gathered_context,
        "nodes_visited": ["Greeting", "Qualify"],
    }
    await async_session.flush()

    stats = await get_call_stats(workflow_id=world.workflow.id)

    assert {item["node"]: item["count"] for item in stats["ended_at_node"]} == {
        "Greeting": 1,
        "Qualify": 1,
        "Wrap up": 1,
    }


async def test_call_stats_group_the_same_error_across_calls(
    world, as_user, async_session
):
    as_user(world.user)
    world.crashed.gathered_context = {
        "call_status": "error",
        "call_disposition": "error",
        "mapped_call_disposition": "error",
        "error": "Failed to initiate call: HTTP 400 to +14155550199 "
        "with api_key=sk-live-999999",
    }
    await async_session.flush()

    stats = await get_call_stats(workflow_id=world.workflow.id)

    assert [item["count"] for item in stats["top_errors"]] == [2]


async def test_call_stats_for_another_organisations_agent_is_not_found(world, as_user):
    as_user(world.user)

    with pytest.raises(HTTPException) as error:
        await get_call_stats(workflow_id=world.foreign.id)

    assert error.value.status_code == 404


# ---------------------------------------------------------------------------
# get_call
# ---------------------------------------------------------------------------


async def test_get_call_defaults_to_the_summary(world, as_user):
    as_user(world.user)

    result = await get_call(call_id=world.good.id)

    assert set(result) == {"call_id", "workflow_id", "summary"}
    assert result["workflow_id"] == world.workflow.id
    summary = result["summary"]
    assert summary["call_type"] == "outbound"
    assert summary["direction"] == "outbound"
    assert summary["mode"] == "twilio"
    assert summary["duration_seconds"] == 95
    assert summary["disposition"] == "qualified"
    assert summary["error"] is None
    assert summary["agent_version"] == 1
    assert summary["has_transcript"] is False
    assert summary["has_recording"] is False
    assert summary["created_at"].startswith(str(datetime.now(UTC).year))


async def test_get_call_reports_the_failure_and_recording_flags(
    world, as_user, async_session
):
    as_user(world.user)
    world.crashed.recording_url = "recordings/1.wav"
    world.crashed.transcript_url = "transcripts/1.txt"
    world.crashed.cost_info = {"dograh_token_usage": 12.5}
    await async_session.flush()

    summary = (await get_call(call_id=world.crashed.id))["summary"]

    assert summary["error"].startswith("TTS connection closed")
    assert summary["call_status"] == "pipeline_error"
    assert summary["has_transcript"] is True
    assert summary["has_recording"] is True
    assert summary["cost"] == {"dograh_token_usage": 12.5}
    assert "recordings/1.wav" not in str(summary)


async def test_get_call_checks_the_call_belongs_to_the_agent(world, as_user):
    as_user(world.user)

    with pytest.raises(HTTPException) as error:
        await get_call(call_id=world.sibling_call.id, workflow_id=world.workflow.id)
    assert error.value.status_code == 404
    assert error.value.detail == (
        f"Call {world.sibling_call.id} not found for this agent"
    )

    owned = await get_call(call_id=world.sibling_call.id, workflow_id=world.sibling.id)
    assert owned["workflow_id"] == world.sibling.id


async def test_get_call_for_another_organisations_call_is_not_found(world, as_user):
    as_user(world.user)

    with pytest.raises(HTTPException) as error:
        await get_call(call_id=world.foreign_call.id)
    assert error.value.status_code == 404

    as_user(world.other_user)
    assert (await get_call(call_id=world.foreign_call.id))["call_id"] == (
        world.foreign_call.id
    )


async def test_get_call_rejects_unknown_sections_and_lists_the_allowed_ones(
    world, as_user
):
    as_user(world.user)

    with pytest.raises(HTTPException) as error:
        await get_call(call_id=world.good.id, sections=["summary", "recording"])

    assert error.value.status_code == 422
    assert "['recording']" in error.value.detail
    for section in CALL_SECTIONS:
        assert section in error.value.detail


async def test_timeline_reads_as_a_conversation_and_pages(world, as_user):
    as_user(world.user)

    first = (await get_call(call_id=world.crashed.id, sections=["timeline"], limit=4))[
        "timeline"
    ]
    rest = (
        await get_call(
            call_id=world.crashed.id,
            sections=["timeline"],
            offset=first["next_offset"],
            limit=50,
        )
    )["timeline"]

    assert first["total"] == 6
    assert first["offset"] == 0
    assert first["next_offset"] == 4
    assert rest["next_offset"] is None
    events = first["events"] + rest["events"]
    assert [event["type"] for event in events] == [
        "node_transition",
        "agent",
        "user",
        "latency",
        "tool_call",
        "error",
    ]
    transition, agent, user, latency, tool_call, error = events
    assert transition["to_node"] == "Greeting"
    assert agent["text"] == "Hello, how can I help?"
    assert agent["turn"] == 1
    assert user["text"] == f"Call me back on {MASKED_CUSTOMER_NUMBER}"
    assert user["node"] == "Greeting"
    assert latency["response_seconds"] == 1.234
    assert latency["ttfb_seconds"] == {"stt": 0.21, "llm": 0.62}
    assert tool_call["tool"] == "book_callback"
    assert tool_call["status"] == "failed"
    assert tool_call["arguments"] == {
        "phone_number": MASKED_CUSTOMER_NUMBER,
        "api_key": "[redacted]",
    }
    assert "CRM returned 500" in tool_call["result"]
    assert error["fatal"] is True
    assert error["source"] == "ElevenLabsTTSService#0"
    assert "abc123secret" not in error["message"]


def test_timeline_marks_tool_calls_by_outcome():
    def tool(call_id, name):
        return {
            "type": "rtf-function-call-start",
            "payload": {"function_name": name, "tool_call_id": call_id},
        }

    def result(call_id, value):
        return {
            "type": "rtf-function-call-end",
            "payload": {"function_name": "x", "tool_call_id": call_id, "result": value},
        }

    timeline = build_timeline(
        [
            tool("a", "lookup"),
            tool("b", "transfer"),
            tool("c", "save"),
            result("a", '{"status": "success", "name": "Ada"}'),
            result("c", "{'status': 'failed', 'reason': 'busy'}"),
            {
                "type": "rtf-user-transcription",
                "payload": {"text": "interim", "final": False},
            },
            "not an event",
        ]
    )

    assert [(entry["tool"], entry["status"]) for entry in timeline] == [
        ("lookup", "completed"),
        ("transfer", "no_result"),
        ("save", "failed"),
    ]


def test_timeline_keeps_each_responses_latency_separate():
    def ttfb(kind, seconds, turn=3):
        return {
            "type": "rtf-ttfb-metric",
            "payload": {"ttfb_seconds": seconds, "kind": kind},
            "turn": turn,
        }

    timeline = build_timeline(
        [
            ttfb("stt", 0.2),
            ttfb("llm", 0.5),
            {
                "type": "rtf-function-call-start",
                "payload": {"function_name": "lookup", "tool_call_id": "a"},
                "turn": 3,
            },
            # Recorded before stages were labelled: an LLM measurement.
            {"type": "rtf-ttfb-metric", "payload": {"ttfb_seconds": 0.9}, "turn": 3},
            ttfb("llm", 0.4),
            ttfb("tts", 0.1),
            {
                "type": "rtf-latency-measured",
                "payload": {"latency_seconds": 2.5},
                "turn": 3,
            },
            ttfb("llm", 0.3, turn=4),
        ]
    )

    assert timeline == [
        {"type": "latency", "turn": 3, "ttfb_seconds": {"stt": 0.2, "llm": 0.5}},
        {"type": "tool_call", "turn": 3, "tool": "lookup", "status": "no_result"},
        {
            "type": "latency",
            "turn": 3,
            "ttfb_seconds": {"llm": 0.9, "tts": 0.1},
            "response_seconds": 2.5,
        },
        {"type": "latency", "turn": 4, "ttfb_seconds": {"llm": 0.3}},
    ]


async def test_variables_mask_phone_numbers_unless_asked_not_to(world, as_user):
    as_user(world.user)

    masked = (await get_call(call_id=world.good.id, sections=["variables"]))[
        "variables"
    ]
    plain = (
        await get_call(
            call_id=world.good.id, sections=["variables"], mask_phone_numbers=False
        )
    )["variables"]

    assert masked["in"]["phone_number"] == MASKED_CUSTOMER_NUMBER
    assert masked["out"]["customer_phone"] == MASKED_CUSTOMER_NUMBER
    assert masked["out"]["nodes_visited"] == ["Greeting", "Wrap up"]
    assert CUSTOMER_NUMBER not in str(masked)
    assert plain["in"]["phone_number"] == CUSTOMER_NUMBER
    assert plain["out"]["customer_phone"] == CUSTOMER_NUMBER


async def test_long_values_are_cut_and_say_so(world, as_user, async_session):
    as_user(world.user)
    world.good.gathered_context = {"notes": "a" * 5000}
    await async_session.flush()

    notes = (await get_call(call_id=world.good.id, sections=["variables"]))[
        "variables"
    ]["out"]["notes"]

    assert notes.startswith("a" * _call_views.MAX_STRING_LENGTH)
    assert notes.endswith("[truncated, 3000 more characters]")


async def test_settings_show_what_the_call_ran_with_and_no_connection_detail(
    world, as_user
):
    as_user(world.user)

    settings = (await get_call(call_id=world.good.id, sections=["settings"]))[
        "settings"
    ]
    without_snapshot = (await get_call(call_id=world.short.id, sections=["settings"]))[
        "settings"
    ]

    assert settings["mode"] == "pipeline"
    assert settings["agent_version"] == 1
    assert settings["services"] == {
        "llm": {"provider": "openai", "model": "gpt-4.1", "temperature": 0.1},
        "tts": {
            "provider": "elevenlabs",
            "voice": "21m00Tcm4TlvDq8ikWAM",
            "speed": 1.0,
        },
    }
    assert settings["call_settings"]["max_call_duration"] == 300
    assert "api_key_index" not in str(settings)
    assert "base_url" not in str(settings)
    assert without_snapshot["services"] is None
    assert any(
        "no recorded model snapshot" in note for note in without_snapshot["notes"]
    )


async def test_telephony_keeps_the_hangup_detail_and_drops_the_raw_callback(
    world, as_user
):
    as_user(world.user)

    telephony = (await get_call(call_id=world.good.id, sections=["telephony"]))[
        "telephony"
    ]
    browser = (await get_call(call_id=world.short.id, sections=["telephony"]))[
        "telephony"
    ]

    assert telephony["provider"] == "twilio"
    assert telephony["hangup_cause"] == "NORMAL_CLEARING"
    assert telephony["status_callbacks"] == [
        {
            "status": "completed",
            "timestamp": "2026-11-02T10:02:00+00:00",
            "duration": "95",
            "SipResponseCode": "200",
            "hangup_cause": "NORMAL_CLEARING",
        }
    ]
    assert "AC-secret-account" not in str(telephony)
    assert "+15550001111" not in str(telephony)
    assert browser["status_callbacks"] == []
    assert browser["notes"]


async def test_webhooks_report_delivery_status_without_payload_or_secrets(
    world, as_user, db_session
):
    as_user(world.user)
    delivery, _ = await db_session.create_webhook_delivery(
        workflow_run_id=world.good.id,
        organization_id=world.user.selected_organization_id,
        endpoint_url="https://hooks.example.com/in/secret-path?token=shh",
        payload={"customer": "Ada", "phone": CUSTOMER_NUMBER},
        max_attempts=5,
        webhook_name="CRM sync",
        custom_headers=[{"key": "Authorization", "value": "Bearer hunter2"}],
        credential_uuid="33333333-3333-4333-8333-333333333333",
        webhook_node_id="node-9",
    )
    await db_session.schedule_webhook_delivery_retry(
        delivery.id,
        attempt_count=2,
        scheduled_for=datetime.now(UTC) + timedelta(minutes=5),
        last_error="HTTP 503 from receiver\nretrying",
        last_status_code=503,
    )

    webhooks = (await get_call(call_id=world.good.id, sections=["webhooks"]))[
        "webhooks"
    ]
    none = (await get_call(call_id=world.short.id, sections=["webhooks"]))["webhooks"]

    [entry] = webhooks["deliveries"]
    assert entry["name"] == "CRM sync"
    assert entry["target_host"] == "hooks.example.com"
    assert entry["status"] == "pending"
    assert entry["status_code"] == 503
    assert entry["attempt_count"] == 2
    assert entry["max_attempts"] == 5
    assert entry["last_error"] == "HTTP 503 from receiver retrying"
    assert entry["next_attempt_at"] and entry["created_at"] and entry["updated_at"]
    for leaked in ("secret-path", "shh", "hunter2", "Ada", "33333333"):
        assert leaked not in str(webhooks)
    assert none["deliveries"] == []


async def test_webhook_deliveries_are_scoped_to_the_organisation(world, db_session):
    await db_session.create_webhook_delivery(
        workflow_run_id=world.good.id,
        organization_id=world.user.selected_organization_id,
        endpoint_url="https://hooks.example.com/in",
        payload={},
        max_attempts=5,
        webhook_node_id="node-1",
    )

    own = await db_session.list_webhook_deliveries_for_run(
        world.good.id, world.user.selected_organization_id
    )
    foreign = await db_session.list_webhook_deliveries_for_run(
        world.good.id, world.other_user.selected_organization_id
    )

    assert len(own) == 1
    assert "payload" not in own[0] and "custom_headers" not in own[0]
    assert foreign == []


async def test_get_call_returns_every_section_in_one_read(world, as_user):
    as_user(world.user)

    result = await get_call(call_id=world.good.id, sections=list(CALL_SECTIONS))

    assert set(result) == {"call_id", "workflow_id", *CALL_SECTIONS}
    assert CUSTOMER_NUMBER not in str(result)


# ---------------------------------------------------------------------------
# get_call_transcript
# ---------------------------------------------------------------------------


async def test_transcript_for_another_run_is_unavailable(world, as_user, async_session):
    as_user(world.user)
    world.good.transcript_url = f"transcripts/{world.foreign_call.id}.txt"
    await async_session.flush()
    with pytest.raises(HTTPException) as error:
        await get_call_transcript(call_id=world.good.id)
    assert error.value.status_code == 404
    assert error.value.detail == "Transcript not found"


async def test_transcript_checks_agent_ownership_when_given(
    world, as_user, monkeypatch
):
    as_user(world.user)
    download = AsyncMock(return_value="[00:01] user: hello\n")
    monkeypatch.setattr(
        "api.mcp_server.tools.call_history.download_run_transcript_text", download
    )

    assert await get_call_transcript(call_id=world.good.id) == "[00:01] user: hello\n"
    assert (
        await get_call_transcript(call_id=world.good.id, workflow_id=world.workflow.id)
        == "[00:01] user: hello\n"
    )
    with pytest.raises(HTTPException) as error:
        await get_call_transcript(call_id=world.good.id, workflow_id=world.sibling.id)
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        await get_call_transcript(call_id=world.foreign_call.id)
    assert error.value.status_code == 404
    assert download.await_count == 2


# ---------------------------------------------------------------------------
# Through the in-process MCP client the builder uses
# ---------------------------------------------------------------------------


async def test_call_tools_are_registered_and_callable_through_the_mcp_client(world):
    token = builder_mcp_user.set(world.user)
    try:
        async with Client(mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
            assert {"list_calls", "get_call", "get_call_stats"} <= set(tools)
            assert set(tools["get_call"].input_schema["properties"]) == {
                "call_id",
                "workflow_id",
                "sections",
                "offset",
                "limit",
                "mask_phone_numbers",
            }
            assert tools["get_call"].input_schema["required"] == ["call_id"]
            assert set(tools["list_calls"].input_schema["properties"]) == {
                "workflow_id",
                "limit",
                "min_duration_seconds",
                "disposition",
                "failed_only",
                "since",
                "call_type",
            }
            assert tools["list_calls"].input_schema["required"] == ["workflow_id"]
            assert tools["get_call"].annotations.read_only_hint is True
            assert "next_offset" in tools["get_call"].description
            assert "ended_at_node" in tools["get_call_stats"].description
            assert "agent_version" in tools["list_calls"].description

            summary = await client.call_tool(
                "get_call", {"call_id": world.good.id, "workflow_id": world.workflow.id}
            )
            assert summary.data["summary"]["disposition"] == "qualified"

            missing = await client.call_tool(
                "get_call",
                {"call_id": world.foreign_call.id},
                raise_on_error=False,
            )
            assert missing.is_error is True
    finally:
        builder_mcp_user.reset(token)


def test_a_tool_result_stored_as_text_is_scrubbed_like_the_dictionary_it_was():
    # Call logs keep a tool's result as `str(result)`, so the key names that
    # are redacted in a dictionary have to be redacted in its repr too.
    result = {
        "token": "customer-session-secret",
        "session_token": "two words",
        "credentials": "user:pass",
        "x-signature": "abc123",
        "max_tokens": 200,
        "status": "ok",
    }
    as_dict = _call_views.scrub({"result": result})["result"]
    as_text = _call_views.scrub({"result": str(result)})["result"]
    for secret in ("customer-session-secret", "two words", "user:pass", "abc123"):
        assert secret not in str(as_dict)
        assert secret not in as_text
    for scrubbed in (str(as_dict), as_text):
        assert "200" in scrubbed and "ok" in scrubbed
    # Ordinary talk about tokens is left alone.
    said = "Use the token system. Tokens: 40 in, 12 out. dograh_token_usage: 52"
    assert _call_views.redact_secrets_in_text(said) == said
