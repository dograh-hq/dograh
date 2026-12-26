from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.services.pipecat.realtime_feedback_events import (
    build_bot_text_event,
    build_function_call_start_event,
    stamp_realtime_feedback_event,
)
from api.services.workflow.dto import QANodeData
from api.services.workflow.qa import analysis


@pytest.fixture
def qa_mocks(monkeypatch):
    summarize = AsyncMock(return_value="Previous conversation summary")
    evaluate = AsyncMock(return_value='{"tags": [], "summary": "Reviewed"}')
    monkeypatch.setattr(
        analysis,
        "create_qa_llm_service",
        AsyncMock(return_value=(object(), "qa-model")),
    )
    monkeypatch.setattr(analysis, "ensure_node_summaries", AsyncMock(return_value={}))
    monkeypatch.setattr(analysis, "setup_langfuse_parent_context", lambda _: None)
    monkeypatch.setattr(analysis, "_generate_conversation_summary", summarize)
    monkeypatch.setattr(analysis, "_run_llm_inference", evaluate)
    return summarize, evaluate


@pytest.mark.asyncio
async def test_qa_previous_conversation_excludes_later_node_visits(qa_mocks):
    events = [
        stamp_realtime_feedback_event(
            build_bot_text_event(text=text),
            timestamp=f"2026-01-01T12:00:0{index}+00:00",
            turn=index,
            node_id=node_id,
            node_name=node_name,
        )
        for index, (node_id, node_name, text) in enumerate(
            [
                ("a", "Collect", "First collection attempt"),
                ("b", "Verify", "Verification requests a retry"),
                ("a", "Collect", "Second collection attempt"),
                ("c", "Finish", "Final confirmation"),
            ]
        )
    ]
    run = SimpleNamespace(logs={"realtime_feedback_events": events}, usage_info={})
    qa_data = QANodeData(
        name="QA", qa_system_prompt="{{previous_conversation_summary}}"
    )
    summarize, evaluate = qa_mocks

    result = await analysis.run_per_node_qa_analysis(qa_data, run, 1, {}, None)

    assert list(result["node_results"]) == ["a", "b", "c"]
    collect_transcript = evaluate.await_args_list[0].args[1][0]["content"]
    assert "First collection attempt" in collect_transcript
    assert "Second collection attempt" in collect_transcript

    earlier_context, final_context = summarize.await_args_list
    assert earlier_context.args[4] == "Verify"
    assert earlier_context.args[2] == "[0.0s] assistant: First collection attempt"
    assert final_context.args[4] == "Finish"
    assert final_context.args[2].splitlines() == [
        "[0.0s] assistant: First collection attempt",
        "[1.0s] assistant: Verification requests a retry",
        "[2.0s] assistant: Second collection attempt",
    ]


@pytest.mark.asyncio
async def test_first_assessed_node_includes_prior_tool_only_node(qa_mocks):
    events = [
        stamp_realtime_feedback_event(
            build_function_call_start_event(
                function_name="lookup_account", tool_call_id="lookup-1"
            ),
            timestamp="2026-01-01T12:00:00+00:00",
            turn=0,
            node_id="lookup",
            node_name="Lookup",
        ),
        stamp_realtime_feedback_event(
            build_bot_text_event(text="I found your account"),
            timestamp="2026-01-01T12:00:01+00:00",
            turn=1,
            node_id="confirm",
            node_name="Confirm",
        ),
    ]
    run = SimpleNamespace(logs={"realtime_feedback_events": events}, usage_info={})
    qa_data = QANodeData(
        name="QA", qa_system_prompt="{{previous_conversation_summary}}"
    )
    summarize, evaluate = qa_mocks

    result = await analysis.run_per_node_qa_analysis(qa_data, run, 1, {}, None)

    assert list(result["node_results"]) == ["confirm"]
    summarize.assert_awaited_once()
    assert summarize.await_args.args[2] == "[0.0s] [tool_call]: lookup_account"
    assert summarize.await_args.args[4] == "Confirm"
    assert evaluate.await_args.args[2] == "Previous conversation summary"
