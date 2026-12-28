"""Present prior workflow actions without advertising unavailable tools."""

import json
from typing import Any

from pipecat.processors.aggregators.llm_context import (
    NOT_GIVEN,
    LLMContext,
    LLMContextMessage,
)
from pipecat.utils.types import is_given


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass  # Tool results can also be plain text.
    return value


def _action_record(function: dict | None, result: Any) -> dict:
    # Use an explicitly labeled observation on the unprivileged input channel.
    # An assistant message here can be treated as a prefilled answer, causing
    # silence after a transition or the model reading the record aloud.
    label = "[Past action]"
    record = {}
    if function:
        # Name the unavailable action in the warning. A generic warning let
        # some models claim they repeated the action without a new call.
        action = function["name"].replace("_", " ").replace("-", " ")
        label += f" You cannot use {json.dumps(action, ensure_ascii=False)} again."
        record["input"] = _decode(function.get("arguments"))
    record["result"] = _decode(result)
    return {
        "role": "user",
        "content": label
        + "\n"
        + json.dumps(record, ensure_ascii=False, separators=(",", ":")),
    }


def project_tool_history(
    messages: list[LLMContextMessage], available: set[str]
) -> list[LLMContextMessage]:
    """Render completed, unavailable calls as data in this request only.

    A transition can change the schema before its result lands. Match by
    call ID at inference time, leaving Pipecat's live history untouched for
    pending results, checkpoints and a possible return to the earlier node.
    """
    projected = []
    pending = {}
    records = []
    for message in messages:
        # Provider-specific metadata (e.g. Gemini signatures) passes through.
        if not isinstance(message, dict):
            projected.append(message)
            continue
        if message.get("role") == "tool":
            function = pending.pop(message.get("tool_call_id"), None)
            if function and function["name"] in available:
                projected.append(message)
            elif message.get("content") != "IN_PROGRESS":
                records.append(_action_record(function, message.get("content")))
            continue

        # Parallel calls can return in any order. Never insert text between a
        # native assistant tool call and its remaining tool responses.
        if records:
            projected.extend(records)
            records.clear()

        if not message.get("tool_calls"):
            projected.append(message)
            continue
        active = []
        for call in message["tool_calls"]:
            function = call["function"]
            pending[call["id"]] = function
            if function["name"] in available:
                active.append(call)
        if len(active) == len(message["tool_calls"]):
            projected.append(message)
        elif active:
            projected.append({**message, "tool_calls": active})
        elif message.get("content"):
            projected.append({k: v for k, v in message.items() if k != "tool_calls"})
    projected.extend(records)
    return projected


class ToolHistoryAdapterMixin:
    """Project universal messages before Pipecat serializes provider-specific input."""

    async def get_llm_invocation_params(self, context: LLMContext, **kwargs):
        tools = context.tools
        available = set(self.builtin_tools)
        if is_given(tools):
            available.update(tool.name for tool in tools.standard_tools)
        request = LLMContext(
            messages=project_tool_history(context.get_messages(), available),
            tools=tools,
            tool_choice=context.tool_choice
            if available or is_given(tools)
            else NOT_GIVEN,
        )
        return await super().get_llm_invocation_params(request, **kwargs)
