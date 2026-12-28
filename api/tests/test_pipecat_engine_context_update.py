"""Tests for verifying context is updated before next LLM completion during node transitions.

This module tests that when the LLM calls a node transition function, the context is
properly updated with the function call result BEFORE the next LLM completion is triggered.

The key behavior being tested:
1. LLM calls a transition function (e.g., "collect_info")
2. The function result is added to the context
3. The new node's system prompt is set
4. Only THEN is the next LLM completion triggered

This ensures proper conversation flow where the LLM sees its previous tool call
result in the context when generating the next response.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import List
from unittest.mock import AsyncMock, patch

import pytest
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
)
from pipecat.tests.mock_transport import MockTransport
from pipecat.transports.base_transport import TransportParams

from api.services.pipecat.service_factory import DograhLLMService
from api.services.workflow.dto import ReactFlowDTO
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow.pipecat_engine_custom_tools import CustomToolManager
from api.services.workflow.tools.calculator import safe_calculator
from api.services.workflow.workflow_graph import WorkflowGraph
from api.tests.conftest import (
    AGENT_SYSTEM_PROMPT,
    END_CALL_SYSTEM_PROMPT,
    START_CALL_SYSTEM_PROMPT,
)
from api.tests.pipecat_test_utils import run_engine_test_pipeline
from pipecat.tests import (
    ContextCapturingMockLLM,
    MockLLMService,
    MockTTSService,
)


async def run_pipeline_and_capture_context(
    workflow: WorkflowGraph,
    mock_steps: List[List],
    set_node_delay: float = 0.0,
) -> tuple[ContextCapturingMockLLM, LLMContext]:
    """Run a pipeline with context-capturing mock LLM.

    Args:
        workflow: The workflow graph to use.
        mock_steps: List of chunk lists for each LLM generation step.
        set_node_delay: Optional delay (in seconds) to introduce in set_node
            to simulate the race condition where on_context_updated runs slowly.

    Returns:
        Tuple of (ContextCapturingMockLLM, LLMContext) for assertions.
    """
    # Create our context-capturing LLM
    llm = ContextCapturingMockLLM(mock_steps=mock_steps, chunk_delay=0.001)

    # Create MockTTSService
    tts = MockTTSService(mock_audio_duration_ms=40, frame_delay=0)

    # Create MockTransport for simulating transport behavior
    mock_transport = MockTransport(
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
            audio_out_end_silence_secs=0,
        ),
    )

    # Create LLM context
    context = LLMContext()

    # Add assistant context aggregator
    assistant_params = LLMAssistantAggregatorParams()
    context_aggregator = LLMContextAggregatorPair(
        context, assistant_params=assistant_params
    )
    assistant_context_aggregator = context_aggregator.assistant()

    # Create PipecatEngine with the workflow
    engine = PipecatEngine(
        llm=llm,
        context=context,
        workflow=workflow,
        call_context_vars={"customer_name": "Test User"},
        workflow_run_id=1,
    )

    # Wrap set_node with a delay to simulate slow on_context_updated
    if set_node_delay > 0:
        original_set_node = engine.set_node

        async def delayed_set_node(node_id: str, **kwargs):
            await asyncio.sleep(set_node_delay)
            await original_set_node(node_id, **kwargs)

        engine.set_node = delayed_set_node

    # Create the pipeline
    pipeline = Pipeline(
        [
            mock_transport.input(),
            llm,
            tts,
            mock_transport.output(),
            assistant_context_aggregator,
        ]
    )

    # Create pipeline task
    task = PipelineWorker(pipeline, params=PipelineParams(), enable_rtvi=False)

    engine.call_worker = task

    # Patch DB calls
    with patch(
        "api.db:db_client.get_organization_id_by_workflow_run_id",
        new_callable=AsyncMock,
        return_value=1,
    ):
        await run_engine_test_pipeline(task, engine, mock_transport)

    return llm, context


@pytest.mark.asyncio
async def test_reentering_a_node_rebinds_only_its_current_tools(three_node_workflow):
    llm = MockLLMService(mock_chunks=[])
    llm.register_function("external", AsyncMock())
    engine = PipecatEngine(
        llm=llm,
        context=LLMContext(),
        workflow=three_node_workflow,
        call_context_vars={},
        workflow_run_id=1,
    )
    engine._custom_tool_manager = CustomToolManager(engine)
    engine._get_organization_id = AsyncMock(return_value=7)
    tool = SimpleNamespace(category="calculator", tool_uuid="test-calculator")
    three_node_workflow.nodes["start"].tool_uuids = [tool.tool_uuid]
    with patch("api.db:db_client.get_tools_by_uuids", return_value=[tool]) as lookup:
        await engine.set_node("start")
        lookup.assert_awaited_once_with([tool.tool_uuid], 7)
        original = {
            name: llm._functions[name].handler
            for name in ("safe_calculator", "collect_info")
        }
        await engine.set_node("agent")
        assert original.keys().isdisjoint(llm._functions)
        await engine.set_node("start")

    assert "external" in llm._functions
    assert "end_call" not in llm._functions
    assert {
        schema.name for schema in engine.context.tools.standard_tools
    } == original.keys()
    for name, handler in original.items():
        # Simulate a runner that retained an old callback before the switch.
        assert llm._functions[name].handler is not handler
        callback = AsyncMock()
        await handler(
            SimpleNamespace(
                function_name=name,
                tool_call_id=f"stale_{name}",
                result_callback=callback,
            )
        )
        callback.assert_awaited_once()
        assert "not currently available" in callback.await_args.args[0]


@pytest.mark.asyncio
async def test_example_replaces_tool_guidance_across_three_transitions():
    example = (
        Path(__file__).resolve().parents[2] / "ui/public/examples/current-tools.json"
    )
    definition = json.loads(example.read_text())["workflow_definition"]
    workflow = WorkflowGraph(ReactFlowDTO.model_validate(definition))
    names = ["hold_slot", "review_booking", "confirm_booking"]
    steps = [
        MockLLMService.create_function_call_chunks(name, {}, f"call_{name}")
        for name in names
    ]
    steps.append(MockLLMService.create_text_chunks("Practice booking complete."))
    llm, context = await run_pipeline_and_capture_context(workflow, steps)

    assert len(llm.captured_contexts) == 4
    for index, snapshot in enumerate(llm.captured_contexts):
        prompt = snapshot["system_prompt"]
        assert prompt.count("## CURRENT TOOLS") == 1
        assert [name for name in names if name in prompt] == names[index : index + 1]
        # Unsupported requests can come before the very first tool call.
        assert (
            "If no current tool can perform the requested action, say you "
            "cannot do it and do not call any tool." in prompt
        )
        assert "Never invent results." in prompt
        messages = snapshot["messages"]
        assert "## CURRENT TOOLS" not in str(messages)
        assert [m["tool_call_id"] for m in messages if m.get("role") == "tool"] == [
            f"call_{name}" for name in names[:index]
        ]
    assert "No tools are available now" in llm.get_system_prompt_at_step(3)

    # The mock captures stored messages. Check how the production adapter
    # renders that same conversation on the last node and on a retry.
    adapter = DograhLLMService.adapter_class()
    for _ in range(2):
        request = await adapter.get_llm_invocation_params(
            context,
            system_instruction=llm.get_system_prompt_at_step(3),
            convert_developer_to_user=True,
        )
        assert not request["tools"]
        messages = request["messages"]
        assert sum(m["role"] == "system" for m in messages) == 1
        assert all(m["role"] != "tool" and "tool_calls" not in m for m in messages)
        records = [
            m["content"].split("\n", 1)
            for m in messages
            if str(m.get("content")).startswith("[Past action]")
        ]
        assert [label for label, _ in records] == [
            '[Past action] You cannot use "hold slot" again.',
            '[Past action] You cannot use "review booking" again.',
            '[Past action] You cannot use "confirm booking" again.',
        ]
        assert all(
            json.loads(body)["result"] == {"status": "done"} for _, body in records
        )
    assert sum(m.get("role") == "tool" for m in context.messages) == 3


@pytest.mark.asyncio
async def test_historical_tools_cannot_run_from_another_node(three_node_workflow):
    calculator = SimpleNamespace(category="calculator", tool_uuid="test-calculator")
    three_node_workflow.nodes["start"].tool_uuids = [calculator.tool_uuid]
    for node in three_node_workflow.nodes.values():
        node.extraction_enabled = False

    call = MockLLMService.create_function_call_chunks
    steps = [
        call("safe_calculator", {"expression": "2 * 3"}, "original"),
        call("collect_info", {}, "move"),
        call("safe_calculator", {"expression": "4 * 5"}, "stale_tool"),
        call("collect_info", {}, "stale_transition"),
        call("end_call", {}, "finish"),
        call("safe_calculator", {"expression": "6 * 7"}, "stale_at_end"),
        MockLLMService.create_text_chunks("Goodbye!"),
    ]
    with (
        patch("api.db:db_client.get_tools_by_uuids", return_value=[calculator]),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.safe_calculator",
            wraps=safe_calculator,
        ) as calculate,
    ):
        llm, context = await run_pipeline_and_capture_context(
            three_node_workflow, steps
        )

    calculate.assert_called_once_with("2 * 3")
    assert "collect_info, safe_calculator" in llm.get_system_prompt_at_step(0)
    assert "safe_calculator" not in llm.get_system_prompt_at_step(2)
    assert "end_call" in llm.get_system_prompt_at_step(4)
    assert "No tools are available now" in llm.get_system_prompt_at_step(5)
    results = {
        m["tool_call_id"]: m["content"]
        for m in context.messages
        if m.get("role") == "tool"
    }
    assert json.loads(results["original"]) == {"expression": "2 * 3", "result": 6}
    for call_id in ("stale_tool", "stale_transition", "stale_at_end"):
        assert "not currently available" in results[call_id]


class TestContextUpdateBeforeNextCompletion:
    """Test that context is properly updated before the next LLM completion."""

    @pytest.mark.asyncio
    async def test_single_transition_updates_context_before_next_completion(
        self, three_node_workflow: WorkflowGraph
    ):
        """Test that a single transition function call updates context before next LLM generation.

        Scenario:
        1. Start node generates response with "collect_info" function call
        2. Engine processes the function call and transitions to agent node
        3. VERIFY: Before agent node's LLM generation, context should have:
           - The tool call result from "collect_info"
           - The agent node's system prompt (not start node's)

        This test introduces a delay in set_node (called by on_context_updated) to simulate
        the race condition where the context frame might reach the LLM before the node
        transition completes. The test verifies the context is still correctly updated.
        """
        # Step 0 (Start node): call collect_info to transition to agent
        step_0_chunks = MockLLMService.create_function_call_chunks(
            function_name="collect_info",
            arguments={},
            tool_call_id="call_transition_1",
        )

        # Step 1 (Agent node): call end_call to transition to end
        step_1_chunks = MockLLMService.create_function_call_chunks(
            function_name="end_call",
            arguments={},
            tool_call_id="call_transition_2",
        )

        # Step 2 (End node): text response (end node has no outgoing edges)
        step_2_chunks = MockLLMService.create_text_chunks("Goodbye!")

        mock_steps = [step_0_chunks, step_1_chunks, step_2_chunks]

        llm, _ = await run_pipeline_and_capture_context(
            workflow=three_node_workflow,
            mock_steps=mock_steps,
            set_node_delay=0.05,  # Introduce 50ms delay in set_node
        )

        # Should have been called 3 times: start node, agent node, end node
        assert llm.get_current_step() == 3, (
            f"Expected 3 LLM generations (start, agent, end), got {llm.get_current_step()}"
        )

        # Verify step 0 (start node) had start node's system prompt
        step_0_prompt = llm.get_system_prompt_at_step(0)
        assert START_CALL_SYSTEM_PROMPT in step_0_prompt, (
            f"Step 0 should have start node prompt, got: {step_0_prompt[:100]}"
        )

        # Verify step 1 (agent node) had:
        # 1. The agent node's system prompt (not start node's)
        step_1_prompt = llm.get_system_prompt_at_step(1)
        assert AGENT_SYSTEM_PROMPT in step_1_prompt, (
            f"Step 1 should have agent node prompt, got: {step_1_prompt[:100]}"
        )
        assert START_CALL_SYSTEM_PROMPT not in step_1_prompt, (
            "Step 1 should NOT have start node prompt anymore"
        )

        # 2. The tool call result from collect_info
        step_1_context = llm.get_context_at_step(1)
        assert step_1_context is not None, "Should have captured context at step 1"

        # Look for the tool response message in the context
        has_tool_response = any(
            msg.get("role") == "tool" or msg.get("tool_call_id")
            for msg in step_1_context["messages"]
        )
        assert has_tool_response, (
            f"Step 1 should have tool response in context. Messages: "
            f"{[m.get('role') for m in step_1_context['messages']]}"
        )

    @pytest.mark.asyncio
    async def test_sequential_transitions_maintain_correct_context(
        self, three_node_workflow: WorkflowGraph
    ):
        """Test that sequential transitions maintain correct context at each step.

        Scenario:
        1. Start node: LLM calls "collect_info" -> transitions to agent
        2. Agent node: LLM calls "end_call" -> transitions to end
        3. Each step should have the correct system prompt and previous tool results

        This test also introduces a delay in set_node to verify the race condition
        is handled correctly.
        """
        # Step 0 (Start node): call collect_info to transition to agent
        step_0_chunks = MockLLMService.create_function_call_chunks(
            function_name="collect_info",
            arguments={},
            tool_call_id="call_transition_1",
        )

        # Step 1 (Agent node): call end_call to transition to end
        step_1_chunks = MockLLMService.create_function_call_chunks(
            function_name="end_call",
            arguments={},
            tool_call_id="call_transition_2",
        )

        # Step 2 (End node): text response
        step_2_chunks = MockLLMService.create_text_chunks("Goodbye!")

        mock_steps = [step_0_chunks, step_1_chunks, step_2_chunks]

        llm, _ = await run_pipeline_and_capture_context(
            workflow=three_node_workflow,
            mock_steps=mock_steps,
            set_node_delay=0.05,  # Introduce 50ms delay in set_node
        )

        # Verify all three nodes were executed
        assert llm.get_current_step() == 3, (
            f"Expected 3 steps, got {llm.get_current_step()}"
        )

        # Step 0: Start node - should have start prompt
        assert START_CALL_SYSTEM_PROMPT in llm.get_system_prompt_at_step(0)

        # Step 1: Agent node - should have agent prompt
        assert AGENT_SYSTEM_PROMPT in llm.get_system_prompt_at_step(1)

        # Step 2: End node - should have end prompt
        assert END_CALL_SYSTEM_PROMPT in llm.get_system_prompt_at_step(2)

        # Verify each subsequent step has the previous tool results
        step_1_ctx = llm.get_context_at_step(1)
        step_2_ctx = llm.get_context_at_step(2)

        # Step 1 should have tool result from collect_info
        step_1_has_tool = any(
            msg.get("role") == "tool" or msg.get("tool_call_id")
            for msg in step_1_ctx["messages"]
        )
        assert step_1_has_tool, "Agent node should see collect_info tool result"

        # Step 2 should have tool results from both transitions
        step_2_tool_messages = [
            msg
            for msg in step_2_ctx["messages"]
            if msg.get("role") == "tool" or msg.get("tool_call_id")
        ]
        assert len(step_2_tool_messages) >= 2, (
            f"End node should see at least 2 tool results, got {len(step_2_tool_messages)}"
        )

    @pytest.mark.asyncio
    async def test_context_messages_preserve_conversation_history(
        self, three_node_workflow: WorkflowGraph
    ):
        """Test that conversation history is preserved across node transitions.

        The context should accumulate:
        - System messages (updated per node)
        - Assistant messages (LLM responses)
        - Tool call messages and results
        """
        # Step 0 (Start node): call collect_info to transition to agent
        step_0_chunks = MockLLMService.create_function_call_chunks(
            function_name="collect_info",
            arguments={},
            tool_call_id="call_transition_1",
        )

        # Step 1 (Agent node): call end_call to transition to end
        step_1_chunks = MockLLMService.create_function_call_chunks(
            function_name="end_call",
            arguments={},
            tool_call_id="call_transition_2",
        )

        # Step 2 (End node): text response
        step_2_chunks = MockLLMService.create_text_chunks("Goodbye!")

        mock_steps = [step_0_chunks, step_1_chunks, step_2_chunks]

        llm, _ = await run_pipeline_and_capture_context(
            workflow=three_node_workflow,
            mock_steps=mock_steps,
        )

        # Get context at each step
        ctx_0 = llm.get_context_at_step(0)
        ctx_1 = llm.get_context_at_step(1)
        ctx_2 = llm.get_context_at_step(2)

        # Message count should increase as conversation progresses
        assert len(ctx_1["messages"]) > len(ctx_0["messages"]), (
            "Context at step 1 should have more messages than step 0"
        )

        assert len(ctx_2["messages"]) > len(ctx_1["messages"]), (
            "Context at step 2 should have more messages than step 1"
        )

        # Verify assistant messages are accumulated
        assistant_messages_at_step_2 = [
            msg for msg in ctx_2["messages"] if msg.get("role") == "assistant"
        ]
        assert len(assistant_messages_at_step_2) >= 2, (
            "Should have at least 2 assistant messages by step 2"
        )
