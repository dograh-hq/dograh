"""An End node reached mid-turn must still hang up promptly on Gemini Live."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai.types import Blob, Content, LiveServerContent, LiveServerMessage, Part
from pipecat.frames.frames import (
    EndFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext

from api.services.pipecat.realtime.gemini_live import DograhGeminiLiveLLMService
from api.services.pipecat.worker_runner import run_pipeline_worker
from api.services.workflow import pipecat_engine
from api.services.workflow.pipecat_engine import PipecatEngine
from api.tests.test_speech_playback_pipeline import ControlledOutput


def _audio():
    pcm = b"\x01\x00" * 2400
    return LiveServerMessage(
        server_content=LiveServerContent(
            model_turn=Content(
                parts=[
                    Part(inline_data=Blob(data=pcm, mime_type="audio/pcm;rate=24000"))
                ]
            )
        )
    )


def _turn_complete():
    return LiveServerMessage(server_content=LiveServerContent(turn_complete=True))


@pytest.fixture
async def gemini_call(three_node_workflow_no_variable_extraction):
    workflow = three_node_workflow_no_variable_extraction
    service = DograhGeminiLiveLLMService(api_key="test")
    # Replace network I/O only; turn handling, response boundaries, the speech
    # tracker and the transport's media queue are the real ones.
    service._connect = AsyncMock()
    service._context = LLMContext()
    service._handled_initial_context = True
    output = ControlledOutput(sample_rate=24000)
    engine = PipecatEngine(
        workflow=workflow, call_context_vars={}, llm=service, is_realtime=True
    )
    engine.set_transport_output(output)
    engine.active_agent.current_node = workflow.nodes["agent"]
    engine._perform_variable_extraction_if_needed = AsyncMock()
    engine.end_call_with_reason = AsyncMock()

    async def set_node(*_args, **_kwargs):
        await service._reconnect_for_node_transition()

    engine.set_node = set_node
    worker = PipelineWorker(Pipeline([service, output]), enable_rtvi=False)
    engine.call_worker = worker
    ready = asyncio.Event()
    boundaries = []

    @worker.event_handler("on_pipeline_started")
    async def started(*_):
        ready.set()

    @service.event_handler("on_before_push_frame")
    async def pushed(_processor, frame):
        if isinstance(frame, LLMFullResponseStartFrame):
            boundaries.append("start")
        elif isinstance(frame, LLMFullResponseEndFrame):
            boundaries.append("end")

    async def move_to_end_node():
        transition = await engine._create_transition_func("end_call", "end")
        result = AsyncMock()
        await transition(SimpleNamespace(arguments={}, result_callback=result))
        assert result.await_args.args == ({"status": "done"},)
        return asyncio.create_task(
            result.await_args.kwargs["properties"].on_context_updated()
        )

    runner = asyncio.create_task(run_pipeline_worker(worker))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        yield SimpleNamespace(
            service=service,
            engine=engine,
            boundaries=boundaries,
            move_to_end_node=move_to_end_node,
        )
    finally:
        if not runner.done():
            await worker.queue_frame(EndFrame())
        await asyncio.wait_for(runner, 3)
        await engine.opening.close()


@pytest.mark.asyncio
async def test_end_node_hangs_up_after_its_reply_when_transition_cut_off_a_turn(
    gemini_call,
):
    # The goodbye and the transition share a turn, so turn_complete never comes.
    await gemini_call.service._handle_msg_model_turn(_audio())
    finishing = await gemini_call.move_to_end_node()
    try:
        await gemini_call.service._handle_msg_model_turn(_audio())
        await asyncio.sleep(0.05)
        assert not finishing.done()

        await gemini_call.service._handle_msg_turn_complete(_turn_complete())
        await asyncio.wait_for(asyncio.shield(finishing), 2)
    finally:
        finishing.cancel()
        await asyncio.gather(finishing, return_exceptions=True)

    assert gemini_call.boundaries == ["start", "end", "start", "end"]
    gemini_call.engine.end_call_with_reason.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("replies", [False, True])
async def test_end_node_only_waits_briefly_for_a_realtime_reply_to_start(
    gemini_call, monkeypatch, replies
):
    monkeypatch.setattr(
        pipecat_engine, "END_NODE_REPLY_START_TIMEOUT_SECONDS", 0.2, raising=False
    )
    await gemini_call.service._handle_msg_model_turn(_audio())
    finishing = await gemini_call.move_to_end_node()
    try:
        if replies:
            # A reply that has started is never cut short by the start window.
            await gemini_call.service._handle_msg_model_turn(_audio())
            await asyncio.sleep(0.4)
            assert not finishing.done()
            await gemini_call.service._handle_msg_turn_complete(_turn_complete())
        await asyncio.wait_for(asyncio.shield(finishing), 2)
    finally:
        finishing.cancel()
        await asyncio.gather(finishing, return_exceptions=True)

    gemini_call.engine.end_call_with_reason.assert_awaited_once()
