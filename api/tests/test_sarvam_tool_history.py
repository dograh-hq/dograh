"""Sarvam rejects tool calls in the messages of a request that sends no tools.

Entering an end node is itself a tool call, and an end node has no tools, so
its goodbye always made such a request.
"""

import json

import pytest
from openai import NOT_GIVEN
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.sarvam.llm import SarvamLLMSettings

from api.services.pipecat.service_factory import SarvamLLMService


def _call(call_id: str, name: str, arguments: dict | None = None) -> list[dict]:
    return [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments or {}),
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": '{"status": "done"}'},
    ]


HISTORY = [
    {"role": "user", "content": "Book me for 4:30."},
    *_call("c1", "book_appointment", {"time": "16:30"}),
    *_call("c2", "book_appointment", {"time": "17:30"}),
    {"role": "user", "content": "Thanks, bye."},
    *_call("c3", "end_call"),
]


async def _params(messages, tools=None):
    service = SarvamLLMService(
        api_key="test-key",
        settings=SarvamLLMSettings(model="sarvam-105b-conversations"),
    )
    context = LLMContext(messages=messages)
    if tools is not None:
        context.set_tools(ToolsSchema(standard_tools=tools))
    return service.build_chat_completion_params(
        await service._invocation_params(context, system_instruction="Say goodbye.")
    )


@pytest.mark.parametrize("tools", [None, []], ids=["unset", "empty"])
@pytest.mark.asyncio
async def test_past_calls_are_declared_but_not_callable(tools):
    params = await _params(HISTORY, tools)

    assert [tool["function"]["name"] for tool in params["tools"]] == [
        "book_appointment",
        "end_call",
    ]
    assert params["tool_choice"] == "none"
    # The booking result must still reach the model.
    assert [m["role"] for m in params["messages"]].count("tool") == 3


@pytest.mark.asyncio
async def test_a_node_with_tools_sends_only_its_own():
    transfer = FunctionSchema(
        name="transfer", description="Transfer", properties={}, required=[]
    )

    params = await _params(HISTORY, [transfer])

    assert [tool["function"]["name"] for tool in params["tools"]] == ["transfer"]
    assert params.get("tool_choice", NOT_GIVEN) is NOT_GIVEN


@pytest.mark.asyncio
async def test_history_without_calls_sends_no_tools():
    params = await _params([{"role": "user", "content": "Hello"}])

    assert not params.get("tools")
    assert not params.get("tool_choice")
