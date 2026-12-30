"""Opening policy across cascade and realtime, without provider network calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.audio.vad.vad_analyzer import VADState
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    StopFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMUserAggregator,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.turns.user_start import MinWordsUserTurnStartStrategy
from pipecat.turns.user_stop import ExternalUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from api.services.pipecat.call_opening import OpeningInputGate
from api.services.pipecat.run_pipeline import _create_opening_input_gate
from api.services.pipecat.speech_playback import PlaybackOutcome
from api.services.workflow.pipecat_engine import PipecatEngine
from api.tests.test_call_start_sequence import Call

D = FrameDirection.DOWNSTREAM


def gate():
    value = OpeningInputGate()
    value.push_frame = AsyncMock()
    return value


@pytest.mark.parametrize("realtime", [False, True])
@pytest.mark.asyncio
async def test_delayed_start_is_from_connection_even_when_pipeline_starts_late(
    monkeypatch, realtime
):
    call = Call(monkeypatch, fetch_task=None, is_child=not realtime)
    engine = call.engine
    engine._is_realtime = realtime
    engine.active_agent.workflow.nodes["start"] = SimpleNamespace(
        delayed_start=True,
        delayed_start_duration=0.2,
        greeting=None,
        greeting_type="text",
        is_start=True,
    )
    await call.transport.handlers["on_client_connected"](call.transport, None)
    # Simulate time spent starting the pipeline before its readiness callback.
    engine.opening.deadline.armed_at -= 0.3
    await asyncio.wait_for(
        call.task.handlers["on_pipeline_started"](call.task, None), 0.1
    )
    engine.queue_node_opening.assert_awaited_once()
    await engine.opening.close()


@pytest.mark.parametrize("realtime", [False, True])
@pytest.mark.asyncio
async def test_delayed_start_waits_and_closing_prevents_opening(monkeypatch, realtime):
    call = Call(monkeypatch, fetch_task=None, is_child=not realtime)
    call.engine._is_realtime = realtime
    call.engine.active_agent.workflow.nodes["start"] = SimpleNamespace(
        delayed_start=True,
        delayed_start_duration=10,
    )
    started = await call.ready()
    try:
        await asyncio.sleep(0.02)
        call.engine.queue_node_opening.assert_not_awaited()
        await call.engine.opening.close()
        await asyncio.wait_for(started, 0.2)
        call.engine.queue_node_opening.assert_not_awaited()
    finally:
        started.cancel()
        await asyncio.gather(started, return_exceptions=True)


@pytest.mark.asyncio
async def test_realtime_caller_first_hands_retained_audio_to_the_provider(
    monkeypatch,
):
    call = Call(monkeypatch, fetch_task=None, is_child=False)
    engine = call.engine
    engine._is_realtime = True
    engine.active_agent.workflow.nodes["start"] = SimpleNamespace(
        delayed_start=True,
        delayed_start_duration=0.01,
    )
    engine.opening.input_gate = retained = gate()
    retained._vad = SimpleNamespace(
        analyze_audio=AsyncMock(return_value=VADState.SPEAKING)
    )
    audio = InputAudioRawFrame(b"\x01\x02" * 320, 16000, 1)
    await retained.process_frame(audio, D)
    service = SimpleNamespace(
        handle_prerecorded_greeting=AsyncMock(),
        wait_for_input_ready=AsyncMock(),
    )
    engine.active_agent.llm = service
    await asyncio.wait_for(await call.ready(), 1)
    async with asyncio.timeout(1):
        while retained.push_frame.await_count != 1:
            await asyncio.sleep(0)
    engine.queue_node_opening.assert_not_awaited()
    assert retained.push_frame.await_args_list[0].args[0] is audio
    service.handle_prerecorded_greeting.assert_awaited_once_with(engine.context, None)
    service.wait_for_input_ready.assert_awaited_once()
    await engine.opening.close()


@pytest.mark.asyncio
async def test_provider_readiness_timeout_ends_call_and_retains_input_until_cleanup(
    monkeypatch,
):
    monkeypatch.setattr(
        "api.services.workflow.pipecat_engine.INITIAL_AGENT_STARTUP_TIMEOUT_SECONDS",
        0.01,
    )
    engine = PipecatEngine(workflow=None, call_context_vars={}, is_realtime=True)
    engine.opening.input_gate = retained = gate()
    engine.active_agent.llm = SimpleNamespace(wait_for_input_ready=asyncio.Event().wait)
    engine.end_call_with_reason = AsyncMock()
    await retained.process_frame(InputAudioRawFrame(bytes(640), 16000, 1), D)
    await engine.release_opening_input()
    engine.end_call_with_reason.assert_awaited_once_with("pipeline_error")
    retained.push_frame.assert_not_awaited()
    await engine.opening.close()


@pytest.mark.parametrize("speaking", [False, True])
@pytest.mark.asyncio
async def test_realtime_opening_detects_caller_audio_before_delayed_transcription(
    monkeypatch, speaking
):
    call = Call(monkeypatch, fetch_task=None, is_child=False)
    engine = call.engine
    engine._is_realtime = True
    node = SimpleNamespace(
        delayed_start=True,
        delayed_start_duration=0.4,
        is_start=True,
        greeting=None,
        greeting_type="text",
    )
    engine.active_agent.workflow.nodes["start"] = node
    retained = engine.opening.input_gate = _create_opening_input_gate(
        node, SimpleNamespace(capture_opening_audio=AsyncMock())
    )
    assert retained._vad is not None
    monkeypatch.setattr(
        retained._vad,
        "analyze_audio",
        AsyncMock(return_value=VADState.SPEAKING if speaking else VADState.QUIET),
    )
    retained.push_frame = AsyncMock()
    engine.active_agent.llm = SimpleNamespace(
        handle_prerecorded_greeting=AsyncMock(), wait_for_input_ready=AsyncMock()
    )
    try:
        await call.transport.handlers["on_client_connected"](call.transport, None)
        audio = InputAudioRawFrame(bytes(640), 16000, 1)
        await retained.process_frame(audio, D)
        retained.push_frame.assert_not_awaited()
        # Recognition has not produced even an interim result at the deadline.
        engine.opening.deadline.armed_at -= 0.5
        await asyncio.wait_for(
            call.task.handlers["on_pipeline_started"](call.task, None), 1
        )
        if speaking:
            engine.queue_node_opening.assert_not_awaited()
            async with asyncio.timeout(1):
                while not retained.push_frame.await_count:
                    await asyncio.sleep(0)
            retained.push_frame.assert_awaited_once_with(audio, D)
            transcript = TranscriptionFrame("Hello?", "caller", "")
            await retained.process_frame(transcript, D)
            assert retained.push_frame.await_args.args[0] is transcript
            engine.queue_node_opening.assert_not_awaited()
        else:
            engine.queue_node_opening.assert_awaited_once()
    finally:
        await engine.opening.close()
        await retained.cleanup()


@pytest.mark.parametrize("delay", [None, 0])
def test_no_listening_window_does_not_create_an_opening_vad(delay):
    node = SimpleNamespace(
        delayed_start=delay is not None, delayed_start_duration=delay
    )
    retained = _create_opening_input_gate(
        node, SimpleNamespace(capture_opening_audio=AsyncMock())
    )
    assert retained._vad is None


@pytest.mark.asyncio
async def test_opening_task_can_close_itself_without_self_cancellation():
    engine = PipecatEngine(workflow=None, call_context_vars={})
    completed = asyncio.Event()

    async def close():
        await engine.opening.close()
        completed.set()

    engine.opening.prepare(close())
    await asyncio.wait_for(completed.wait(), 1)
    preparation = AsyncMock()
    engine.opening.prepare(preparation())
    await asyncio.sleep(0)
    preparation.assert_not_awaited()


@pytest.mark.asyncio
async def test_input_replay_preserves_order_when_new_audio_arrives_during_release():
    retained = gate()
    first = InputAudioRawFrame(bytes(640), 16000, 1)
    second = InputAudioRawFrame(bytes(320), 8000, 1)
    await retained.process_frame(first, D)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def send(frame, direction):
        if frame is first:
            entered.set()
            await resume.wait()

    retained.push_frame.side_effect = send
    release = asyncio.create_task(retained.release())
    incoming = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        incoming = asyncio.create_task(retained.process_frame(second, D))
        await asyncio.sleep(0)
        assert not incoming.done()
        resume.set()
        await asyncio.wait_for(asyncio.gather(release, incoming), 1)
        assert [call.args[0] for call in retained.push_frame.await_args_list] == [
            first,
            second,
        ]
    finally:
        resume.set()
        tasks = [release] + ([incoming] if incoming else [])
        for task in tasks:
            task.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1)


@pytest.mark.asyncio
async def test_cascade_retains_turn_boundaries_with_their_transcript():
    retained = gate()
    frames = [
        ProposedUserStartedSpeakingFrame(),
        TranscriptionFrame("Hello", "caller", ""),
        ProposedUserStoppedSpeakingFrame(),
    ]
    for frame in frames:
        await retained.process_frame(frame, D)
    assert retained.heard_speech
    retained.push_frame.assert_not_awaited()
    await retained.release()
    assert [call.args[0] for call in retained.push_frame.await_args_list] == frames


@pytest.mark.asyncio
async def test_discarding_retained_input_keeps_input_that_arrives_later():
    retained = gate()
    for frame in (
        ProposedUserStartedSpeakingFrame(),
        InputAudioRawFrame(bytes(640), 16000, 1),
        TranscriptionFrame("Hello?", "caller", ""),
        ProposedUserStoppedSpeakingFrame(),
    ):
        await retained.process_frame(frame, D)
    retained.discard_retained()
    later = InputAudioRawFrame(bytes(640), 16000, 1)
    await retained.process_frame(later, D)
    retained.push_frame.assert_not_awaited()
    await retained.release()
    retained.push_frame.assert_awaited_once_with(later, D)


@pytest.mark.asyncio
async def test_discard_during_capture_keeps_only_later_audio():
    async def capture(frame):
        if frame is early:
            retained.discard_retained()

    retained = OpeningInputGate(capture_audio=capture)
    retained.push_frame = AsyncMock()
    early = InputAudioRawFrame(bytes(640), 16000, 1)
    reply = InputAudioRawFrame(bytes(640), 16000, 1)
    await retained.process_frame(early, D)
    await retained.process_frame(reply, D)
    await retained.release()
    retained.push_frame.assert_awaited_once_with(reply, D)


def greeting_node(*, allow_interrupt=False, ignore=True):
    return SimpleNamespace(
        id="start",
        name="Start",
        allow_greeting_interrupt=allow_interrupt,
        greeting_interrupt_min_words=2,
        ignore_greeting_speech=ignore,
    )


@pytest.mark.parametrize("ignore", [False, True])
@pytest.mark.asyncio
async def test_realtime_protected_greeting_can_drop_speech_heard_until_it_ends(
    ignore,
):
    engine = PipecatEngine(workflow=None, call_context_vars={}, is_realtime=True)
    input_ready = asyncio.Event()

    async def provider_input():
        await input_ready.wait()

    engine.active_agent.llm = SimpleNamespace(
        wait_for_input_ready=AsyncMock(side_effect=provider_input)
    )
    engine.wait_for_generation_ready = AsyncMock(return_value=True)
    engine.opening.input_gate = retained = gate()
    before = InputAudioRawFrame(b"\x01\x02" * 320, 16000, 1)
    await retained.process_frame(before, D)
    speech = engine.speech_playback.create(greeting=True)
    engine._configure_greeting(speech, greeting_node(ignore=ignore))
    assert (speech.discard_greeting_input is not None) is ignore
    release = asyncio.create_task(engine.release_opening_input(speech))
    try:
        await asyncio.sleep(0)
        during = InputAudioRawFrame(b"\x03\x04" * 320, 16000, 1)
        await retained.process_frame(during, D)
        # The greeting ends while the provider is still starting up; the
        # caller's reply in that gap must survive.
        speech.finish(PlaybackOutcome.PLAYED)
        # No event-loop yield between playback completion and the reply.
        reply = InputAudioRawFrame(b"\x05\x06" * 320, 16000, 1)
        await retained.process_frame(reply, D)
        retained.push_frame.assert_not_awaited()
        input_ready.set()
        await asyncio.wait_for(release, 1)
        pushed = [call.args[0] for call in retained.push_frame.await_args_list]
        assert pushed == ([reply] if ignore else [before, during, reply])
    finally:
        input_ready.set()
        release.cancel()
        await asyncio.gather(release, return_exceptions=True)
        engine.speech_playback.cancel_all()
        await engine.opening.close()


def protected_realtime_opening():
    engine = PipecatEngine(workflow=None, call_context_vars={}, is_realtime=True)
    engine.active_agent.llm = SimpleNamespace(wait_for_input_ready=AsyncMock())
    engine.wait_for_generation_ready = AsyncMock(return_value=True)
    engine.opening.input_gate = retained = gate()
    speech = engine.speech_playback.create(greeting=True)
    engine._configure_greeting(speech, greeting_node())
    return engine, retained, speech


@pytest.mark.asyncio
async def test_reply_survives_when_greeting_ends_before_release_starts():
    # A recorded greeting can finish while queue_node_opening still waits for
    # generation, so release_opening_input only starts after the reply.
    engine, retained, speech = protected_realtime_opening()
    hello = InputAudioRawFrame(b"\x01\x02" * 320, 16000, 1)
    reply = InputAudioRawFrame(b"\x05\x06" * 320, 16000, 1)
    await retained.process_frame(hello, D)
    speech.finish(PlaybackOutcome.PLAYED)
    await asyncio.sleep(0)
    await retained.process_frame(reply, D)
    await asyncio.wait_for(engine.release_opening_input(speech), 1)
    retained.push_frame.assert_awaited_once_with(reply, D)
    await engine.opening.close()


@pytest.mark.asyncio
async def test_later_protected_greeting_does_not_drop_live_input():
    engine, retained, speech = protected_realtime_opening()
    speech.finish(PlaybackOutcome.PLAYED)
    await engine.release_opening_input(speech)
    later = engine.speech_playback.create(greeting=True)
    engine._configure_greeting(later, greeting_node())
    live = InputAudioRawFrame(bytes(640), 16000, 1)
    async with retained._lock:
        processing = asyncio.create_task(retained.process_frame(live, D))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        later.finish(PlaybackOutcome.PLAYED)
    await asyncio.wait_for(processing, 1)
    retained.push_frame.assert_awaited_once_with(live, D)
    await engine.opening.close()


@pytest.mark.parametrize(
    ("realtime", "allow_interrupt"), [(True, True), (False, False)]
)
@pytest.mark.asyncio
async def test_ignoring_greeting_speech_needs_a_protected_realtime_greeting(
    realtime, allow_interrupt
):
    engine = PipecatEngine(workflow=None, call_context_vars={}, is_realtime=realtime)
    speech = engine.speech_playback.create(greeting=True)
    engine._configure_greeting(
        speech, greeting_node(allow_interrupt=allow_interrupt, ignore=True)
    )
    assert speech.discard_greeting_input is None
    engine.speech_playback.cancel_all()


@pytest.mark.parametrize("finalized", [False, True])
@pytest.mark.asyncio
async def test_buffered_transcript_survives_turn_start_interruption(finalized):
    class Release(Frame):
        pass

    class Gate(OpeningInputGate):
        async def process_frame(self, frame, direction):
            if isinstance(frame, Release):
                await self.release()
                return
            await super().process_frame(frame, direction)

    context = LLMContext()
    user = LLMUserAggregator(
        context,
        params=LLMUserAggregatorParams(
            user_turn_strategies=UserTurnStrategies(
                start=[MinWordsUserTurnStartStrategy(min_words=1)],
                stop=[ExternalUserTurnStopStrategy(timeout=30)],
            ),
            user_turn_stop_timeout=30,
        ),
    )
    interim = InterimTranscriptionFrame("Hello", "caller", "")
    buffered = TranscriptionFrame("Hello.", "caller", "", finalized=finalized)
    live = TranscriptionFrame("Can you help?", "caller", "", finalized=True)

    downstream, _ = await run_test(
        Pipeline([Gate(), user]),
        frames_to_send=[
            ProposedUserStartedSpeakingFrame(),
            interim,
            buffered,
            ProposedUserStoppedSpeakingFrame(),
            Release(),
            SleepFrame(0.1),
            ProposedUserStartedSpeakingFrame(),
            live,
            ProposedUserStoppedSpeakingFrame(),
            SleepFrame(0.1),
        ],
    )

    assert context.messages == [
        {"role": "user", "content": "Hello."},
        {"role": "user", "content": "Can you help?"},
    ]
    assert sum(isinstance(frame, LLMContextFrame) for frame in downstream) == 2
    assert sum(isinstance(frame, InterruptionFrame) for frame in downstream) == 2
    assert interim.interruptible
    assert live.interruptible


@pytest.mark.parametrize("terminal", [CancelFrame, EndFrame, StopFrame])
@pytest.mark.asyncio
async def test_terminal_frames_discard_retained_input_and_pass_immediately(terminal):
    retained = gate()
    await retained.process_frame(InputAudioRawFrame(bytes(640), 16000, 1), D)
    end = terminal()
    await retained.process_frame(end, D)
    await retained.release()
    await retained.process_frame(InputAudioRawFrame(bytes(640), 16000, 1), D)
    retained.push_frame.assert_awaited_once_with(end, D)


@pytest.mark.asyncio
async def test_input_retention_overflow_is_reported_instead_of_silently_losing_speech():
    retained = OpeningInputGate(max_audio_seconds=0.01)
    retained.push_frame = AsyncMock()
    retained.push_error = AsyncMock()
    await retained.process_frame(InputAudioRawFrame(bytes(640), 16000, 1), D)
    await retained.release()
    retained.push_frame.assert_not_awaited()
    retained.push_error.assert_awaited_once()
    assert retained.push_error.call_args.kwargs["force_treat_as_permanent"]


@pytest.mark.parametrize("allow_interrupt", [False, True])
@pytest.mark.parametrize("realtime", [False, True])
@pytest.mark.asyncio
async def test_input_waits_for_readiness_and_protected_playback_in_both_pipelines(
    allow_interrupt,
    realtime,
):
    engine = PipecatEngine(workflow=None, call_context_vars={}, is_realtime=realtime)
    generation_entered, generation_ready = asyncio.Event(), asyncio.Event()
    input_entered, input_ready = asyncio.Event(), asyncio.Event()
    playback_entered = asyncio.Event()

    async def generation():
        generation_entered.set()
        return await generation_ready.wait()

    async def provider_input():
        input_entered.set()
        await input_ready.wait()

    engine.active_agent.llm = SimpleNamespace(
        wait_for_input_ready=AsyncMock(side_effect=provider_input)
    )
    engine.wait_for_generation_ready = AsyncMock(side_effect=generation)
    engine.opening.input_gate = retained = gate()
    audio = InputAudioRawFrame(b"\x01\x02" * 320, 16000, 1)
    await retained.process_frame(audio, D)
    speech = engine.speech_playback.create(greeting=True)
    speech.allow_interrupt = allow_interrupt
    original_wait = speech.wait

    async def playback():
        playback_entered.set()
        return await original_wait()

    speech.wait = AsyncMock(side_effect=playback)
    release = asyncio.create_task(engine.release_opening_input(speech))
    try:
        await asyncio.wait_for(generation_entered.wait(), 1)
        retained.push_frame.assert_not_awaited()
        engine.active_agent.llm.wait_for_input_ready.assert_not_awaited()
        generation_ready.set()
        if realtime:
            await asyncio.wait_for(input_entered.wait(), 1)
            retained.push_frame.assert_not_awaited()
            speech.wait.assert_not_awaited()
            input_ready.set()
        if not allow_interrupt:
            await asyncio.wait_for(playback_entered.wait(), 1)
            retained.push_frame.assert_not_awaited()
            speech.finish(PlaybackOutcome.PLAYED)
        await asyncio.wait_for(release, 1)
        retained.push_frame.assert_awaited_once_with(audio, D)
        engine.wait_for_generation_ready.assert_awaited_once()
        if realtime:
            engine.active_agent.llm.wait_for_input_ready.assert_awaited_once()
        else:
            engine.active_agent.llm.wait_for_input_ready.assert_not_awaited()
        assert speech.wait.await_count == int(not allow_interrupt)
    finally:
        release.cancel()
        await asyncio.gather(release, return_exceptions=True)
        engine.speech_playback.cancel_all()
        await engine.opening.close()


@pytest.mark.parametrize("suspended_in", ["capture", "vad"])
@pytest.mark.asyncio
async def test_close_during_audio_preparation_cannot_retain_a_frame(suspended_in):
    entered, resume = asyncio.Event(), asyncio.Event()

    async def suspended(_audio):
        entered.set()
        await resume.wait()
        return VADState.SPEAKING

    retained = OpeningInputGate(
        capture_audio=suspended if suspended_in == "capture" else None,
        vad=SimpleNamespace(analyze_audio=suspended) if suspended_in == "vad" else None,
    )
    retained.push_frame = AsyncMock()
    incoming = asyncio.create_task(
        retained.process_frame(InputAudioRawFrame(bytes(640), 16000, 1), D)
    )
    try:
        await asyncio.wait_for(entered.wait(), 1)
        retained.close()
        resume.set()
        await asyncio.wait_for(incoming, 1)
        assert not retained._frames
        assert retained._audio_seconds == 0
        assert not retained.heard_speech
        await retained.release()
        retained.push_frame.assert_not_awaited()
    finally:
        resume.set()
        incoming.cancel()
        await asyncio.wait_for(asyncio.gather(incoming, return_exceptions=True), 1)


@pytest.mark.asyncio
async def test_close_cancels_warming_and_input_readiness_without_replaying_audio():
    engine = PipecatEngine(workflow=None, call_context_vars={}, is_realtime=True)
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def warming():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    engine.opening.input_gate = retained = gate()
    engine.active_agent.llm = SimpleNamespace(wait_for_input_ready=asyncio.Event().wait)
    await retained.process_frame(InputAudioRawFrame(bytes(640), 16000, 1), D)
    engine.opening.prepare(warming())
    engine.opening.prepare(engine.release_opening_input())
    try:
        await asyncio.wait_for(entered.wait(), 1)
    finally:
        await asyncio.wait_for(engine.opening.close(), 0.2)
    assert cancelled.is_set()
    retained.push_frame.assert_not_awaited()
    assert not engine.opening._preparation
