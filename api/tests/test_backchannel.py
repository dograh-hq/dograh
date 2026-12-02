"""Listening clips never claim a conversational turn or replay stale decisions."""

import asyncio
import io
import json
import time
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pydantic import ValidationError

from api.schemas.backchannel import BackchannelConfiguration
from api.services.pipecat.backchannel_library import decode_clip
from api.services.pipecat.backchannel_mixer import BackchannelMixer, ListeningClip
from api.services.pipecat.backchannel_processor import BackchannelProcessor


@pytest.fixture
async def listener(monkeypatch):
    config = BackchannelConfiguration(
        enabled=True, languages=[{"language": "it-IT", "phrases": ["Mh-mh.", "Mh."]}]
    )
    mixer = BackchannelMixer(None, volume=0.6)
    llm = SimpleNamespace(run_inference=AsyncMock(return_value='{"acknowledge": true}'))
    engine = SimpleNamespace(
        active_agent=SimpleNamespace(
            visit_id="a",
            current_node=SimpleNamespace(id="node"),
            retired=False,
            inference_llm=llm,
        ),
        generation_ready=True,
        speech_playback=SimpleNamespace(greeting_pending=False),
    )
    proc = BackchannelProcessor(
        config=config,
        mixer=mixer,
        engine=engine,
        context=LLMContext(),
        audio_config=None,
        organization_id=1,
    )
    tasks = []

    def create(coro, **kwargs):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(proc, "create_task", create)
    monkeypatch.setattr(proc, "push_frame", AsyncMock())
    monkeypatch.setattr(FrameProcessor, "process_frame", AsyncMock())
    proc.turn_open = proc.incomplete = True
    proc.turn_started = time.monotonic() - 3
    proc.pause_started = time.monotonic() - 1
    proc.clips = [
        ListeningClip("it-IT", "Mh-mh.", np.full(1600, 1000, dtype="<i2").tobytes())
    ]
    yield proc
    proc._closed = True
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_count_only_after_playback_and_keep_context_clean(listener):
    await listener._offer()
    assert listener.mixer.clip
    assert listener.count == 0
    assert not listener.history
    audio = await listener.mixer.mix(bytes(3200))
    assert np.any(np.frombuffer(audio, dtype="<i2"))
    assert listener.count == 1
    assert listener.history[-1]["status"] == "completed"
    assert listener.context.messages == []
    await listener._offer()
    assert listener.mixer.clip is None


@pytest.mark.parametrize(
    "frame",
    [VADUserStartedSpeakingFrame, BotStartedSpeakingFrame, UserStoppedSpeakingFrame],
)
async def test_new_speech_or_turn_end_cancels_unplayed_clip(listener, frame):
    await listener._offer()
    await listener.process_frame(frame(), FrameDirection.UPSTREAM)
    assert listener.mixer.clip is None
    assert not listener.history


async def test_real_audio_preempts_clip_before_speaking_notification(listener):
    await listener._offer()
    real_audio = np.full(320, 1200, dtype="<i2").tobytes()
    assert await listener.mixer.mix(real_audio) == real_audio
    assert not listener.history


async def test_partial_playback_counts_and_records_interruption(listener):
    await listener._offer()
    await listener.mixer.mix(bytes(640))
    await listener.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.UPSTREAM)
    assert listener.count == 1
    assert listener.history[-1]["status"] == "interrupted"


@pytest.mark.parametrize(
    "block",
    [
        "complete",
        "muted",
        "speaking",
        "silent_node",
        "transfer",
        "greeting",
        "unknown_language",
        "cooldown",
    ],
)
async def test_ineligible_moments_stay_silent(listener, block):
    if block == "complete":
        listener.incomplete = False
    elif block == "muted":
        listener.muted = True
    elif block == "speaking":
        listener.bot_speaking = True
    elif block == "silent_node":
        listener.config.disabled_node_ids = ["node"]
    elif block == "transfer":
        listener.engine.active_agent.visit_id = "other"
    elif block == "greeting":
        listener.engine.speech_playback.greeting_pending = True
    elif block == "unknown_language":
        listener._language("de")
    elif block == "cooldown":
        listener.last_started = time.monotonic()
    await listener._offer()
    assert listener.mixer.clip is None


async def test_node_change_between_reservation_and_playback_cancels(listener):
    await listener._offer()
    listener.engine.active_agent.current_node.id = "new"
    assert await listener.mixer.mix(bytes(640)) == bytes(640)
    assert not listener.history


async def test_first_interim_survives_turn_start_broadcast(listener):
    listener.turn_open = False
    await listener.process_frame(
        InterimTranscriptionFrame("e poi", "user", "now"), FrameDirection.DOWNSTREAM
    )
    await listener.process_frame(UserStartedSpeakingFrame(), FrameDirection.UPSTREAM)
    assert listener.interim_text == "e poi"


async def test_model_receives_separate_history_and_rejects_stale_revision(listener):
    listener.config.mode = "workflow_llm"
    listener.interim_text = "e poi abbiamo"
    listener.history.append(
        {"text": "Mh.", "at": time.monotonic() - 10, "status": "completed"}
    )

    async def answer(context, **kwargs):
        state = json.loads(context.messages[0]["content"])
        assert state["user_text"].strip() == "e poi abbiamo"
        assert state["recent_backchannels"][0]["text"] == "Mh."
        listener.revision += 1
        return '{"acknowledge": true}'

    listener.engine.active_agent.inference_llm.run_inference.side_effect = answer
    await listener._judge_latest()
    assert listener._verdict is None
    await listener._offer()
    assert listener.mixer.clip is None


@pytest.mark.parametrize(
    "response", ["certainly!", '{"acknowledge": false}', '{"acknowledge": "true"}']
)
async def test_malformed_or_negative_judge_never_plays(listener, response):
    listener.config.mode = "workflow_llm"
    listener.interim_text = "e poi"
    listener.engine.active_agent.inference_llm.run_inference.return_value = response
    await listener._judge_latest()
    await listener._offer()
    assert listener.mixer.clip is None


def test_locale_matching_never_uses_other_language(listener):
    listener._language("it")
    assert listener.language == "it-IT"
    listener._language("de-DE")
    assert listener.language is None


@pytest.mark.parametrize(
    "payload",
    [
        {"enabled": True},
        {"cooldown_seconds": 1},
        {"pause_ms": 10},
        {"languages": [{"language": "it"}, {"language": "it"}]},
        {"languages": [{"language": "it", "phrases": ["x" * 61]}]},
    ],
)
def test_invalid_configuration_rejected(payload):
    with pytest.raises(ValidationError):
        BackchannelConfiguration.model_validate(payload)


@pytest.mark.parametrize("duration,valid", [(0.25, True), (1.2, False), (0.01, False)])
def test_clip_duration_validation(duration, valid):
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(np.full(int(duration * 16000), 1000, dtype="<i2").tobytes())
    if valid:
        assert decode_clip(output.getvalue(), 16000)
    else:
        with pytest.raises(ValueError):
            decode_clip(output.getvalue(), 16000)


async def test_new_revision_before_first_audio_cancels_model_clip(listener):
    listener.config.mode = "workflow_llm"
    listener._verdict = (listener.revision, True)
    await listener._offer()
    listener.revision += 1
    assert await listener.mixer.mix(bytes(640)) == bytes(640)
    assert not listener.history


async def test_judge_coalesces_latest_revision_without_parallel_requests(listener):
    listener.config.mode = "workflow_llm"
    listener.interim_text = "e poi"
    requests = []

    async def answer(context, **kwargs):
        state = json.loads(context.messages[0]["content"])
        requests.append(state["user_text"].strip())
        if len(requests) == 1:
            listener.interim_text = "e poi abbiamo visto"
            listener.revision += 1
            listener._judge()  # Arrives during the existing request.
        return '{"acknowledge": false}'

    listener.engine.active_agent.inference_llm.run_inference.side_effect = answer
    listener._judge()
    await asyncio.wait_for(listener._judge_task, 2)
    assert requests == ["e poi", "e poi abbiamo visto"]
    assert listener._verdict == (listener.revision, False)


async def test_real_aggregator_and_output_keep_backchannel_out_of_conversation(
    monkeypatch,
):
    from pipecat.audio.turn.base_turn_analyzer import (
        BaseTurnAnalyzer,
        BaseTurnParams,
        EndOfTurnState,
    )
    from pipecat.frames.frames import (
        EndFrame,
        LLMContextFrame,
        VADUserStoppedSpeakingFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineParams, PipelineWorker
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.tests.mock_transport import MockTransport
    from pipecat.transports.base_transport import TransportParams
    from pipecat.turns.user_start import VADUserTurnStartStrategy
    from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
    from pipecat.turns.user_turn_strategies import UserTurnStrategies

    from api.services.pipecat.worker_runner import run_pipeline_worker

    context = LLMContext()
    mixer = BackchannelMixer(None, volume=0.6)
    engine = SimpleNamespace(
        active_agent=SimpleNamespace(
            visit_id="a", current_node=SimpleNamespace(id="node"), retired=False
        ),
        generation_ready=True,
        speech_playback=SimpleNamespace(greeting_pending=False),
    )
    proc = BackchannelProcessor(
        config=BackchannelConfiguration(enabled=True, languages=[{"language": "it"}]),
        mixer=mixer,
        engine=engine,
        context=context,
        audio_config=None,
        organization_id=1,
    )
    monkeypatch.setattr(proc, "_prepare", AsyncMock())
    proc.clips = [
        ListeningClip("it", "Mh.", np.full(3200, 1000, dtype="<i2").tobytes())
    ]

    class IncompleteAnalyzer(BaseTurnAnalyzer):
        speech_triggered = True
        params = BaseTurnParams()

        def append_audio(self, *_):
            return EndOfTurnState.INCOMPLETE

        async def analyze_end_of_turn(self):
            proc.audio_decision(True)
            return EndOfTurnState.INCOMPLETE, None

        def clear(self):
            pass

    pair = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=UserTurnStrategies(
                start=[VADUserTurnStartStrategy()],
                stop=[
                    TurnAnalyzerUserTurnStopStrategy(turn_analyzer=IncompleteAnalyzer())
                ],
            ),
        ),
    )
    frames = []

    class Recorder(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            frames.append(frame)
            await self.push_frame(frame, direction)

    transport = MockTransport(
        params=TransportParams(
            audio_out_enabled=True,
            audio_out_sample_rate=16000,
            audio_out_mixer=mixer,
            audio_out_end_silence_secs=0,
        )
    )
    output_audio = bytearray()
    original_write = transport.output().write_audio_frame

    async def write(frame):
        output_audio.extend(frame.audio)
        return await original_write(frame)

    monkeypatch.setattr(transport.output(), "write_audio_frame", write)
    worker = PipelineWorker(
        Pipeline(
            [
                transport.input(),
                proc,
                pair.user(),
                Recorder(),
                transport.output(),
                pair.assistant(),
            ]
        ),
        params=PipelineParams(audio_out_sample_rate=16000),
        enable_rtvi=False,
    )
    started = asyncio.Event()

    @worker.event_handler("on_pipeline_started")
    async def ready(*_):
        started.set()

    runner = asyncio.create_task(run_pipeline_worker(worker))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await worker.queue_frame(VADUserStartedSpeakingFrame())
        await worker.queue_frame(
            TranscriptionFrame("e poi abbiamo", "u", "", language="it", finalized=True)
        )
        await asyncio.sleep(1.1)
        await worker.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=0.2))
        async with asyncio.timeout(2):
            while not proc.history or proc.history[-1]["status"] != "completed":
                await asyncio.sleep(0.02)
        assert np.any(np.frombuffer(output_audio, dtype="<i2"))
        assert proc.turn_open and proc.count == 1
        assert not any(
            isinstance(frame, (LLMContextFrame, BotStartedSpeakingFrame))
            for frame in frames
        )
        assert context.messages == []
        await worker.queue_frame(VADUserStartedSpeakingFrame())
        await asyncio.sleep(0.05)
        assert proc.count == 1  # Resumption is still the same user turn.
    finally:
        await worker.queue_frame(EndFrame())
        await asyncio.wait_for(runner, 3)


async def test_language_switch_cancels_reserved_clip(listener):
    await listener._offer()
    listener._language("de")
    assert await listener.mixer.mix(bytes(640)) == bytes(640)
    assert not listener.history


async def test_new_speech_invalidates_model_verdict(listener):
    listener.config.mode = "workflow_llm"
    listener._verdict = (listener.revision, True)
    await listener.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.UPSTREAM)
    assert listener._verdict is None


@pytest.fixture
async def flux_listener(listener, monkeypatch):
    from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService

    flux = DeepgramFluxSTTService(api_key="test")
    listener.flux_stt = flux
    listener._flux_state = "open"
    listener.incomplete = False
    for event, handler in listener._flux_handlers.items():
        flux.add_event_handler(event, handler)
    monkeypatch.setattr(flux, "push_frame", AsyncMock())
    monkeypatch.setattr(flux, "broadcast_frame", AsyncMock())
    yield listener
    await asyncio.gather(*(task for _, task in flux._event_tasks))
    for event, handler in listener._flux_handlers.items():
        flux.remove_event_handler(event, handler)


async def test_flux_needs_model_even_when_configuration_is_audio(flux_listener):
    proc = flux_listener
    assert proc.config.mode == "audio"
    assert proc.needs_model
    await proc._offer()
    assert proc.mixer.clip is None
    proc._verdict = (proc.revision, True)
    await proc._offer()
    assert proc.mixer.clip is not None
    await proc.mixer.mix(bytes(3200))
    assert proc.count == 1


@pytest.mark.parametrize("event", ["EagerEndOfTurn", "EndOfTurn", "TurnResumed"])
async def test_flux_events_cancel_pending_playback(flux_listener, event):
    proc = flux_listener
    proc._verdict = (proc.revision, True)
    await proc._offer()
    assert proc.mixer.clip
    await proc.flux_stt._handle_turn_info({"event": event, "transcript": "e poi"})
    await asyncio.gather(*(task for _, task in proc.flux_stt._event_tasks))
    assert proc.mixer.clip is None
    assert not proc.history
    assert proc._verdict is None
    await proc._offer()
    assert proc.mixer.clip is None


async def test_flux_final_transcript_blocks_before_turn_stop(flux_listener):
    proc = flux_listener
    proc._verdict = (proc.revision, True)
    await proc._offer()
    await proc.process_frame(
        TranscriptionFrame("Finito.", "u", "", finalized=True),
        FrameDirection.DOWNSTREAM,
    )
    assert proc.turn_open  # Aggregator hasn't processed the stop proposal yet.
    assert not proc.playback_allowed()
    assert proc.mixer.clip is None


async def test_flux_identical_interims_do_not_starve_judgment(flux_listener):
    proc = flux_listener
    proc.user_speaking = True
    frame = InterimTranscriptionFrame("e poi abbiamo", "u", "", language="it")
    await proc.process_frame(frame, FrameDirection.DOWNSTREAM)
    revision = proc.revision
    for _ in range(5):
        await asyncio.sleep(0.12)
        await proc.process_frame(
            InterimTranscriptionFrame("e poi abbiamo", "u", "", language="it"),
            FrameDirection.DOWNSTREAM,
        )
    await proc._judge_task
    assert proc.revision == revision
    assert proc._verdict == (revision, True)
    assert proc.engine.active_agent.inference_llm.run_inference.await_count == 1
    assert proc.mixer.clip is None  # Still speaking.
