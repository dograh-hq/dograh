from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.services.pipecat.realtime_feedback_events import (
    build_bot_text_event,
    stamp_realtime_feedback_event,
)
from api.services.workflow.qa import analysis, node_summary


@pytest.mark.asyncio
async def test_per_node_qa_uses_centralized_qa_llm_service():
    qa_data = SimpleNamespace(qa_system_prompt="Review the call")
    event = stamp_realtime_feedback_event(
        build_bot_text_event(text="hello"),
        timestamp="2026-01-01T12:00:00+00:00",
        turn=0,
        node_id="start",
        node_name="Start",
    )
    workflow_run = SimpleNamespace(
        logs={"realtime_feedback_events": [event]},
        initial_context={},
    )
    llm = object()
    qa_llm_factory = AsyncMock(return_value=(llm, "default"))

    with (
        patch.object(
            analysis,
            "create_qa_llm_service",
            new=qa_llm_factory,
        ),
        patch.object(
            analysis,
            "ensure_node_summaries",
            new=AsyncMock(return_value={"start": {"summary": "Start node"}}),
        ),
        patch.object(
            analysis,
            "_run_llm_inference",
            new=AsyncMock(return_value='{"tags": [], "summary": "ok"}'),
        ),
        patch.object(analysis, "setup_langfuse_parent_context", return_value=None),
        patch.object(analysis, "add_qa_span_to_trace"),
    ):
        await analysis.run_per_node_qa_analysis(
            qa_data,
            workflow_run,
            workflow_run_id=123,
            workflow_definition={},
            definition_id=None,
        )

    qa_llm_factory.assert_awaited_once_with(qa_data, workflow_run)


@pytest.mark.asyncio
async def test_node_summary_uses_centralized_qa_llm_service():
    qa_data = SimpleNamespace()
    workflow_run = SimpleNamespace(initial_context={}, workflow=None)
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "data": {
                    "name": "Start",
                    "prompt": "Help the caller",
                    "tool_uuids": [],
                },
            }
        ],
        "edges": [],
    }
    summary = 'Resolved {{user_intent}}: {"user_intent": "support"}'
    llm = SimpleNamespace(run_inference=AsyncMock(return_value=summary))
    qa_llm_factory = AsyncMock(return_value=(llm, "default"))

    with (
        patch.object(
            node_summary,
            "create_qa_llm_service",
            new=qa_llm_factory,
        ),
        patch.object(node_summary, "create_node_summary_trace", return_value=None),
    ):
        result = await node_summary.ensure_node_summaries(
            workflow_definition,
            definition_id=None,
            workflow_run=workflow_run,
            qa_data=qa_data,
        )

    assert result["start"]["summary"] == summary
    qa_llm_factory.assert_awaited_once_with(qa_data, workflow_run)


def _one_node_definition(node_summaries=None):
    definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "data": {"name": "Start", "prompt": "Help the caller"},
            }
        ],
        "edges": [],
    }
    if node_summaries is not None:
        definition["node_summaries"] = node_summaries
    return definition


async def _ensure(workflow_definition, llm, db):
    with (
        patch.object(
            node_summary,
            "create_qa_llm_service",
            new=AsyncMock(return_value=(llm, "default")),
        ),
        patch.object(node_summary, "create_node_summary_trace", return_value=None),
        patch.object(node_summary, "db_client", db),
    ):
        return await node_summary.ensure_node_summaries(
            workflow_definition,
            definition_id=7,
            workflow_run=SimpleNamespace(initial_context={}, workflow=None),
            qa_data=SimpleNamespace(),
        )


@pytest.mark.asyncio
async def test_failed_node_summary_is_not_cached():
    """One transient LLM error must not leave an empty summary for every later run."""
    db = SimpleNamespace(update_definition_node_summaries=AsyncMock())
    failing = SimpleNamespace(run_inference=AsyncMock(side_effect=TimeoutError()))

    result = await _ensure(_one_node_definition(), failing, db)

    assert node_summary.get_node_summary_text(result, "start") == ""
    db.update_definition_node_summaries.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_cached_node_summary_is_regenerated():
    db = SimpleNamespace(update_definition_node_summaries=AsyncMock())
    llm = SimpleNamespace(run_inference=AsyncMock(return_value="Greets the caller."))

    result = await _ensure(_one_node_definition({"start": {"summary": ""}}), llm, db)

    assert result["start"]["summary"] == "Greets the caller."
    db.update_definition_node_summaries.assert_awaited_once_with(
        7, {"start": {"summary": "Greets the caller."}}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cached",
    [{"summary": "Cached."}, "Cached."],
    ids=["current-format", "legacy-plain-string"],
)
async def test_cached_node_summary_is_reused(cached):
    db = SimpleNamespace(update_definition_node_summaries=AsyncMock())
    llm = SimpleNamespace(run_inference=AsyncMock())

    result = await _ensure(_one_node_definition({"start": cached}), llm, db)

    assert result == {"start": cached}
    llm.run_inference.assert_not_awaited()
    db.update_definition_node_summaries.assert_not_awaited()
