"""QA replies whose "tags" field is not a list are coerced to a list.

The QA prompt is user-editable, so a model can answer with ``"tags": null`` or
``"tags": "USER_FRUSTRATED"``. ``run_integrations`` iterates ``node_result["tags"]``
to build the run's top-level tags: ``null`` raised ``TypeError`` there (no
annotations saved, no webhook sent) and a string was split into characters.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.services.workflow.qa import analysis as qa_analysis


async def _whole_call_tags(tags):
    qa_data = SimpleNamespace(qa_system_prompt="Summarize: {transcript}")
    workflow_run = SimpleNamespace(
        logs={
            "realtime_feedback_events": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi there"},
            ]
        },
        usage_info={"call_duration_seconds": 12},
    )
    reply = json.dumps({"tags": tags, "summary": "ok", "call_quality_score": 7})
    with (
        patch.object(
            qa_analysis, "build_conversation_structure", return_value=[{"x": 1}]
        ),
        patch.object(qa_analysis, "format_transcript", return_value="user: hello"),
        patch.object(qa_analysis, "compute_call_metrics", return_value={}),
        patch.object(
            qa_analysis,
            "create_qa_llm_service",
            new=AsyncMock(return_value=(object(), "gpt-4o")),
        ),
        patch.object(
            qa_analysis, "_run_llm_inference", new=AsyncMock(return_value=reply)
        ),
        patch.object(qa_analysis, "setup_langfuse_parent_context", return_value=None),
        patch.object(qa_analysis, "add_qa_span_to_trace", return_value=None),
    ):
        result = await qa_analysis._run_whole_call_qa_analysis(
            qa_data, workflow_run, workflow_run_id=1
        )
    return result["node_results"]["whole_call"]["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        (None, []),
        ("USER_FRUSTRATED", ["USER_FRUSTRATED"]),
        ({"tag": "USER_FRUSTRATED"}, [{"tag": "USER_FRUSTRATED"}]),
        (7, []),
        (["A", {"tag": "B"}], ["A", {"tag": "B"}]),
        ({"tag": ["X"]}, []),
    ],
)
async def test_whole_call_qa_tags_are_always_a_list(tags, expected):
    assert await _whole_call_tags(tags) == expected


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        (None, []),
        ("A", ["A"]),
        ({"tag": "A", "reason": "r"}, [{"tag": "A", "reason": "r"}]),
        ({"tag": ["A"]}, []),
        ({"reason": "no tag key"}, []),
        (["A", {"tag": "B"}, {"tag": 3}, None, ["C"]], ["A", {"tag": "B"}]),
    ],
)
def test_qa_tags_keeps_only_tags_run_integrations_can_aggregate(tags, expected):
    """Both analysers (per-node and whole-call) store tags through _qa_tags."""
    assert qa_analysis._qa_tags(tags) == expected
