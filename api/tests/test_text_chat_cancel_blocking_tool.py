import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import (
    FunctionCallCancelFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    FunctionCallResultProperties,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
)
from pipecat.processors.frame_processor import FrameDirection

from api.services.workflow.text_chat_runner import (
    _ResponseWindowState,
    _TextChatCaptureProcessor,
    _wait_for_quiescence,
)


def _make_capture_processor():
    response_window = _ResponseWindowState()
    context = LLMContext()
    speech_playback = SimpleNamespace(
        before_output=AsyncMock(),
        after_output=lambda *_args, **_kwargs: None,
        note_output=lambda *_args, **_kwargs: None,
    )
    engine = SimpleNamespace(
        speech_playback=speech_playback,
        should_mute_user=AsyncMock(),
    )
    processor = _TextChatCaptureProcessor(response_window, context, engine)
    pushed: list[tuple[object, FrameDirection]] = []

    async def capture_push(frame, direction=FrameDirection.DOWNSTREAM):
        pushed.append((frame, direction))

    processor.push_frame = capture_push
    return processor, response_window, pushed


@pytest.mark.asyncio
async def test_cancel_frame_clears_blocking_tool_call_and_records_cancelled_event():
    processor, response_window, pushed = _make_capture_processor()

    in_progress = FunctionCallInProgressFrame(
        function_name="slow_http_lookup",
        tool_call_id="call-1",
        arguments={"q": "status"},
        cancel_on_interruption=True,
    )
    cancel = FunctionCallCancelFrame(
        function_name="slow_http_lookup",
        tool_call_id="call-1",
        run_llm=True,
    )

    await processor.process_frame(in_progress, FrameDirection.DOWNSTREAM)
    assert response_window.blocking_tool_call_ids == {"call-1"}
    assert not response_window.frontier_is_idle

    await processor.process_frame(cancel, FrameDirection.DOWNSTREAM)
    assert response_window.blocking_tool_call_ids == set()
    assert response_window.frontier_is_idle
    assert [e["type"] for e in processor.events] == [
        "tool_call_started",
        "tool_call_cancelled",
    ]
    assert processor.events[-1]["payload"] == {
        "function_name": "slow_http_lookup",
        "tool_call_id": "call-1",
    }
    assert any(frame is cancel for frame, _ in pushed)


@pytest.mark.asyncio
async def test_wait_for_quiescence_settles_after_blocking_tool_cancelled():
    processor, response_window, _ = _make_capture_processor()
    marker = processor.activity_count

    runner_task = asyncio.create_task(asyncio.sleep(10))
    try:
        await processor.process_frame(
            FunctionCallInProgressFrame(
                function_name="slow_http_lookup",
                tool_call_id="call-timeout",
                arguments={},
                cancel_on_interruption=True,
            ),
            FrameDirection.DOWNSTREAM,
        )

        async def emit_cancel():
            await asyncio.sleep(0.05)
            await processor.process_frame(
                FunctionCallCancelFrame(
                    function_name="slow_http_lookup",
                    tool_call_id="call-timeout",
                    run_llm=False,
                ),
                FrameDirection.DOWNSTREAM,
            )

        cancel_task = asyncio.create_task(emit_cancel())
        await _wait_for_quiescence(
            capture_processor=processor,
            response_window=response_window,
            runner_task=runner_task,
            activity_marker=marker,
            timeout_seconds=1.5,
        )
        await cancel_task
        assert response_window.frontier_is_idle
    finally:
        runner_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner_task


@pytest.mark.asyncio
async def test_cancel_frame_with_followup_llm_turn_waits_for_llm_before_settling():
    response_window = _ResponseWindowState()
    context = LLMContext()
    speech_playback = SimpleNamespace(
        before_output=AsyncMock(),
        after_output=lambda *_args, **_kwargs: None,
        note_output=lambda *_args, **_kwargs: None,
    )
    engine = SimpleNamespace(
        speech_playback=speech_playback,
        should_mute_user=AsyncMock(),
    )
    processor = _TextChatCaptureProcessor(response_window, context, engine)
    aggregator = LLMContextAggregatorPair(
        context, assistant_params=LLMAssistantAggregatorParams()
    ).assistant()
    upstream_context_frames: list[LLMContextFrame] = []

    async def forward_from_processor(frame, direction=FrameDirection.DOWNSTREAM):
        if direction == FrameDirection.DOWNSTREAM:
            await aggregator.process_frame(frame, direction)

    async def forward_from_aggregator(frame, direction=FrameDirection.DOWNSTREAM):
        if direction == FrameDirection.UPSTREAM:
            if isinstance(frame, LLMContextFrame):
                upstream_context_frames.append(frame)
            await processor.process_frame(frame, direction)

    processor.push_frame = forward_from_processor
    aggregator.push_frame = forward_from_aggregator

    marker = processor.activity_count
    llm_completed = False

    runner_task = asyncio.create_task(asyncio.sleep(10))
    try:
        await processor.process_frame(
            FunctionCallInProgressFrame(
                function_name="slow_http_lookup",
                tool_call_id="call-followup",
                arguments={},
                cancel_on_interruption=True,
            ),
            FrameDirection.DOWNSTREAM,
        )

        waiter = asyncio.create_task(
            _wait_for_quiescence(
                capture_processor=processor,
                response_window=response_window,
                runner_task=runner_task,
                activity_marker=marker,
                timeout_seconds=3.0,
            )
        )

        await asyncio.sleep(0.05)
        await processor.process_frame(
            FunctionCallCancelFrame(
                function_name="slow_http_lookup",
                tool_call_id="call-followup",
                run_llm=True,
            ),
            FrameDirection.DOWNSTREAM,
        )

        # Forwarding FunctionCallCancelFrame(run_llm=True) must cause the real
        # assistant aggregator to push an upstream LLMContextFrame on its own.
        assert len(upstream_context_frames) == 1
        assert response_window.blocking_tool_call_ids == set()
        assert response_window.pending_context_requests == 1

        # Hold past TEXT_CHAT_IDLE_SETTLE_SECONDS (0.2s) while the follow-up
        # context request and LLM response are in flight to prove quiescence waits.
        await asyncio.sleep(0.25)
        assert not waiter.done()

        await processor.process_frame(
            LLMFullResponseStartFrame(), FrameDirection.DOWNSTREAM
        )
        await asyncio.sleep(0.25)
        assert not waiter.done()
        assert not llm_completed

        llm_completed = True
        await processor.process_frame(
            LLMFullResponseEndFrame(), FrameDirection.DOWNSTREAM
        )

        await waiter
        assert llm_completed is True
        assert response_window.frontier_is_idle
        assert any(
            msg.get("role") == "tool"
            and msg.get("tool_call_id") == "call-followup"
            and msg.get("content") == "CANCELLED"
            for msg in context.get_messages()
            if isinstance(msg, dict)
        )
    finally:
        runner_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner_task


@pytest.mark.asyncio
async def test_out_of_order_cancel_before_in_progress_drops_stale_start_before_aggregator():
    response_window = _ResponseWindowState()
    context = LLMContext()
    speech_playback = SimpleNamespace(
        before_output=AsyncMock(),
        after_output=lambda *_args, **_kwargs: None,
        note_output=lambda *_args, **_kwargs: None,
    )
    engine = SimpleNamespace(
        speech_playback=speech_playback,
        should_mute_user=AsyncMock(),
    )
    processor = _TextChatCaptureProcessor(response_window, context, engine)
    aggregator = LLMContextAggregatorPair(
        context, assistant_params=LLMAssistantAggregatorParams()
    ).assistant()
    forwarded_to_aggregator: list[object] = []

    async def forward_to_aggregator(frame, direction=FrameDirection.DOWNSTREAM):
        forwarded_to_aggregator.append(frame)
        if direction == FrameDirection.DOWNSTREAM:
            await aggregator.process_frame(frame, direction)

    processor.push_frame = forward_to_aggregator

    cancel = FunctionCallCancelFrame(
        function_name="slow_http_lookup",
        tool_call_id="call-ooo",
        run_llm=False,
    )
    stale_in_progress = FunctionCallInProgressFrame(
        function_name="slow_http_lookup",
        tool_call_id="call-ooo",
        arguments={"q": "status"},
        cancel_on_interruption=True,
    )

    await processor.process_frame(cancel, FrameDirection.DOWNSTREAM)
    await processor.process_frame(stale_in_progress, FrameDirection.DOWNSTREAM)

    assert response_window.blocking_tool_call_ids == set()
    assert response_window.frontier_is_idle
    assert [e["type"] for e in processor.events] == ["tool_call_cancelled"]
    assert stale_in_progress not in forwarded_to_aggregator
    assert all(
        msg.get("content") != "IN_PROGRESS"
        for msg in context.get_messages()
        if isinstance(msg, dict)
    )


@pytest.mark.asyncio
async def test_empty_tool_call_ids_do_not_suppress_each_other():
    processor, response_window, _ = _make_capture_processor()

    await processor.process_frame(
        FunctionCallCancelFrame(
            function_name="tool_one",
            tool_call_id="",
            run_llm=False,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallCancelFrame(
            function_name="tool_two",
            tool_call_id="",
            run_llm=False,
        ),
        FrameDirection.DOWNSTREAM,
    )

    assert response_window.terminal_tool_call_ids == set()
    assert [e["type"] for e in processor.events] == [
        "tool_call_cancelled",
        "tool_call_cancelled",
    ]


@pytest.mark.asyncio
async def test_duplicate_cancel_frame_does_not_emit_duplicate_event():
    processor, response_window, _ = _make_capture_processor()

    await processor.process_frame(
        FunctionCallInProgressFrame(
            function_name="slow_http_lookup",
            tool_call_id="call-dup",
            arguments={},
            cancel_on_interruption=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    cancel = FunctionCallCancelFrame(
        function_name="slow_http_lookup",
        tool_call_id="call-dup",
        run_llm=True,
    )
    await processor.process_frame(cancel, FrameDirection.DOWNSTREAM)
    await processor.process_frame(cancel, FrameDirection.DOWNSTREAM)

    assert response_window.blocking_tool_call_ids == set()
    assert [e["type"] for e in processor.events] == [
        "tool_call_started",
        "tool_call_cancelled",
    ]


@pytest.mark.asyncio
async def test_late_result_after_cancel_does_not_emit_fabricated_result():
    processor, response_window, _ = _make_capture_processor()

    await processor.process_frame(
        FunctionCallInProgressFrame(
            function_name="slow_http_lookup",
            tool_call_id="call-late-result",
            arguments={},
            cancel_on_interruption=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallCancelFrame(
            function_name="slow_http_lookup",
            tool_call_id="call-late-result",
            run_llm=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallResultFrame(
            function_name="slow_http_lookup",
            tool_call_id="call-late-result",
            arguments={},
            result={"ok": True},
        ),
        FrameDirection.DOWNSTREAM,
    )

    assert response_window.blocking_tool_call_ids == set()
    assert [e["type"] for e in processor.events] == [
        "tool_call_started",
        "tool_call_cancelled",
    ]


@pytest.mark.asyncio
async def test_late_cancel_after_result_does_not_emit_cancelled_event():
    processor, response_window, _ = _make_capture_processor()

    await processor.process_frame(
        FunctionCallInProgressFrame(
            function_name="fast_http_lookup",
            tool_call_id="call-late-cancel",
            arguments={},
            cancel_on_interruption=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallResultFrame(
            function_name="fast_http_lookup",
            tool_call_id="call-late-cancel",
            arguments={},
            result={"ok": True},
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallCancelFrame(
            function_name="fast_http_lookup",
            tool_call_id="call-late-cancel",
            run_llm=False,
        ),
        FrameDirection.DOWNSTREAM,
    )

    assert response_window.blocking_tool_call_ids == set()
    assert [e["type"] for e in processor.events] == [
        "tool_call_started",
        "tool_call_result",
    ]


@pytest.mark.asyncio
async def test_cancel_one_blocking_tool_keeps_sibling_blocking_until_it_finishes():
    processor, response_window, _ = _make_capture_processor()

    await processor.process_frame(
        FunctionCallInProgressFrame(
            function_name="slow_tool",
            tool_call_id="call-a",
            arguments={},
            cancel_on_interruption=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallInProgressFrame(
            function_name="fast_tool",
            tool_call_id="call-b",
            arguments={},
            cancel_on_interruption=True,
        ),
        FrameDirection.DOWNSTREAM,
    )

    await processor.process_frame(
        FunctionCallCancelFrame(
            function_name="slow_tool",
            tool_call_id="call-a",
            run_llm=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert response_window.blocking_tool_call_ids == {"call-b"}
    assert response_window.has_blocking_tool_calls
    assert not response_window.frontier_is_idle

    await processor.process_frame(
        FunctionCallResultFrame(
            function_name="fast_tool",
            tool_call_id="call-b",
            arguments={},
            result={"done": True},
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert response_window.blocking_tool_call_ids == set()
    assert response_window.frontier_is_idle
    assert [e["type"] for e in processor.events] == [
        "tool_call_started",
        "tool_call_started",
        "tool_call_cancelled",
        "tool_call_result",
    ]


@pytest.mark.asyncio
async def test_async_tool_intermediate_result_does_not_block_final_result():
    processor, response_window, _ = _make_capture_processor()

    await processor.process_frame(
        FunctionCallInProgressFrame(
            function_name="async_tool",
            tool_call_id="call-async",
            arguments={},
            cancel_on_interruption=False,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallResultFrame(
            function_name="async_tool",
            tool_call_id="call-async",
            arguments={},
            result={"progress": 50},
            properties=FunctionCallResultProperties(is_final=False),
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallResultFrame(
            function_name="async_tool",
            tool_call_id="call-async",
            arguments={},
            result={"progress": 100},
            properties=FunctionCallResultProperties(is_final=True),
        ),
        FrameDirection.DOWNSTREAM,
    )

    assert response_window.blocking_tool_call_ids == set()
    assert [e["type"] for e in processor.events] == [
        "tool_call_started",
        "tool_call_result",
        "tool_call_result",
    ]


@pytest.mark.asyncio
async def test_cancel_non_blocking_tool_records_cancelled_and_blocks_late_result():
    processor, response_window, _ = _make_capture_processor()

    await processor.process_frame(
        FunctionCallInProgressFrame(
            function_name="async_tool",
            tool_call_id="call-async-cancel",
            arguments={},
            cancel_on_interruption=False,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallCancelFrame(
            function_name="async_tool",
            tool_call_id="call-async-cancel",
            run_llm=False,
        ),
        FrameDirection.DOWNSTREAM,
    )
    await processor.process_frame(
        FunctionCallResultFrame(
            function_name="async_tool",
            tool_call_id="call-async-cancel",
            arguments={},
            result={"late": True},
        ),
        FrameDirection.DOWNSTREAM,
    )

    assert response_window.blocking_tool_call_ids == set()
    assert [e["type"] for e in processor.events] == [
        "tool_call_started",
        "tool_call_cancelled",
    ]


@pytest.mark.asyncio
async def test_fast_blocking_tool_normal_completion_still_works():
    processor, response_window, _ = _make_capture_processor()

    await processor.process_frame(
        FunctionCallInProgressFrame(
            function_name="fast_tool",
            tool_call_id="call-fast",
            arguments={"id": 1},
            cancel_on_interruption=True,
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert response_window.blocking_tool_call_ids == {"call-fast"}

    await processor.process_frame(
        FunctionCallResultFrame(
            function_name="fast_tool",
            tool_call_id="call-fast",
            arguments={"id": 1},
            result={"ok": True},
        ),
        FrameDirection.DOWNSTREAM,
    )
    assert response_window.blocking_tool_call_ids == set()
    assert response_window.frontier_is_idle
    assert [e["type"] for e in processor.events] == [
        "tool_call_started",
        "tool_call_result",
    ]
