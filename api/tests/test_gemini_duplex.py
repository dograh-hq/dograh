"""Exercise the Google Realtime catalog and Duplex session without provider access."""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import (
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    SpeechOutputAudioRawFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSTextFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.google.gemini_live_interactions import llm
from pipecat.services.settings import LLMSettings
from pipecat.turns.user_start import ExternalUserTurnStartStrategy

from api.services.configuration.model_connections import model_connection_catalog
from api.services.configuration.registry import GoogleRealtimeLLMConfiguration
from api.services.pipecat.realtime.gemini_duplex import DograhGeminiDuplexLLMService
from api.services.pipecat.realtime.gemini_live import DograhGeminiLiveLLMService
from api.services.pipecat.run_pipeline import _create_realtime_user_turn_config
from api.services.pipecat.service_factory import create_realtime_llm_service


def create(model):
    config = GoogleRealtimeLLMConfiguration(api_key="test", model=model)
    return create_realtime_llm_service(SimpleNamespace(realtime=config), None)


def test_google_catalog_routes_live_models():
    catalog = model_connection_catalog()["services"]["realtime"]["google"]
    model = catalog["settings_schema"]["properties"]["model"]
    assert {"gemini-live-1", "gemini-live-duplex-1"} <= set(model["examples"])
    assert model["default"] == "gemini-3.8-live"
    assert isinstance(create("gemini-live-1"), DograhGeminiLiveLLMService)
    assert isinstance(create("gemini-live-duplex-1"), DograhGeminiDuplexLLMService)
    turns, vad = _create_realtime_user_turn_config(
        "google_realtime", "gemini-live-duplex-1"
    )
    assert vad is None
    assert isinstance(turns.start[0], ExternalUserTurnStartStrategy)
    assert not turns.start[0]._enable_interruptions


class Socket:
    def __init__(self):
        self.sent = []
        self.connected = asyncio.Event()

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        pass

    async def __aiter__(self):
        await self.connected.wait()
        yield '{"event_type":"interaction.connected"}'
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_duplex_opens_once_masks_audio_and_reseeds_on_transition(monkeypatch):
    service = create("gemini-live-duplex-1")
    sockets = [Socket(), Socket()]
    bodies = []

    async def create_interaction():
        bodies.append(await service._create_body())
        return str(len(bodies))

    async def cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(llm, "websocket_connect", AsyncMock(side_effect=sockets))
    service._create_interaction = create_interaction
    service.create_task = lambda coro, name: asyncio.create_task(coro, name=name)
    service.cancel_task = cancel
    service.push_frame = AsyncMock()
    audio = TTSAudioRawFrame(audio=bytes(480), sample_rate=24000, num_channels=1)
    service._synthesize_greeting = AsyncMock(return_value=audio)
    service._context = LLMContext()
    await service._update_settings(LLMSettings(system_instruction="First node"))
    try:
        await service.process_frame(
            TTSSpeakFrame("Welcome!"), FrameDirection.DOWNSTREAM
        )
        await asyncio.sleep(0)
        assert not service.opening_input_ready
        sockets[0].connected.set()
        await asyncio.wait_for(service.wait_for_input_ready(), 2)
        service._synthesize_greeting.assert_awaited_once_with("Welcome!")
        frames = [call.args[0] for call in service.push_frame.await_args_list]
        assert [f.text for f in frames if isinstance(f, TTSTextFrame)] == ["Welcome!"]
        assert frames.count(audio) == 1
        assert "Welcome!" not in bodies[0]["system_instruction"]
        assert bodies[0]["input_mode"] == "silent"
        assert bodies[0]["input"] == [
            {"type": "model_output", "content": [{"type": "text", "text": "Welcome!"}]}
        ]
        assert "First node" in bodies[0]["system_instruction"]
        assert bodies[0]["store"] is False
        assert bodies[0]["model"] == "gemini-live-duplex-1"
        await service._update_settings(LLMSettings(system_instruction="First node"))
        assert service.opening_input_ready
        assert len(bodies) == 1
        service._user_is_muted = True
        frame = InputAudioRawFrame(
            audio=b"\x01\x02" * 160, sample_rate=16000, num_channels=1
        )
        await service._send_user_audio(frame)
        assert base64.b64decode(sockets[0].sent[-1]["data"]) == bytes(320)
        assert frame.audio != bytes(320)
        service._context.add_message({"role": "user", "content": "I need support."})
        sockets[1].connected.set()
        await service._update_settings(LLMSettings(system_instruction="Second node"))
        await asyncio.wait_for(service.wait_for_input_ready(), 2)
        assert sockets[0].sent[-1]["event_type"] == "interaction.complete"
        assert "Second node" in bodies[1]["system_instruction"]
        assert "Welcome!" not in bodies[1]["system_instruction"]
        assert bodies[1]["input_mode"] == "silent"
        assert bodies[1]["input"][0]["content"][0]["text"] == "I need support."
    finally:
        await service._shutdown()


@pytest.mark.asyncio
async def test_recorded_greeting_is_not_requested_again():
    service = create("models/gemini-live-duplex-1")
    service._run_session = AsyncMock()
    service.create_task = lambda coro, name: asyncio.create_task(coro, name=name)
    await service.handle_prerecorded_greeting(LLMContext(), "Welcome back.")
    await service._session_task
    await service.process_frame(TTSSpeakFrame("Duplicate"), FrameDirection.DOWNSTREAM)
    body = await service._create_body()
    assert body["model"] == "gemini-live-duplex-1"
    assert "Wait for them to speak" in body["system_instruction"]
    assert "Welcome back." not in body["system_instruction"]
    assert body["input"][0]["type"] == "model_output"
    assert body["input"][0]["content"][0]["text"] == "Welcome back."
    assert "Duplicate" not in body["system_instruction"]
    service._run_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplex_tts_timeout_uses_natural_greeting():
    service = create("gemini-live-duplex-1")
    service._synthesize_greeting = AsyncMock(side_effect=TimeoutError)
    service._run_session = AsyncMock()
    service.create_task = lambda coro, name: asyncio.create_task(coro, name=name)
    await service._handle_initial_greeting(LLMContext(), "Scripted greeting")
    await service._session_task
    body = await service._create_body()
    assert "input" not in body
    assert "Scripted greeting" not in body["system_instruction"]
    assert "greet the caller" in body["system_instruction"]


@pytest.mark.asyncio
async def test_duplex_trims_only_excess_silence_and_preserves_speech(monkeypatch):
    service = create("gemini-live-duplex-1")
    push = AsyncMock()
    monkeypatch.setattr(llm.GeminiLiveInteractionsLLMService, "push_frame", push)
    silence = SpeechOutputAudioRawFrame(
        audio=bytes(1920), sample_rate=24000, num_channels=1
    )
    speech = SpeechOutputAudioRawFrame(
        audio=b"\x00\x10" * 960, sample_rate=24000, num_channels=1
    )
    await service.push_frame(silence)
    await service.push_frame(
        TTSAudioRawFrame(audio=bytes(48000), sample_rate=24000, num_channels=1)
    )
    await service.push_frame(silence)
    await service.push_frame(speech)
    assert [
        c.args[0]
        for c in push.await_args_list
        if isinstance(c.args[0], SpeechOutputAudioRawFrame)
    ] == [silence, speech]


@pytest.mark.asyncio
async def test_duplex_interleaved_transcripts_keep_speaker_and_id(monkeypatch):
    service = create("gemini-live-duplex-1")
    push = AsyncMock()
    monkeypatch.setattr(llm.GeminiLiveInteractionsLLMService, "push_frame", push)
    service.broadcast_frame = AsyncMock()
    service._restart_model_turn_timer = AsyncMock()
    for source, transcript_id, text in [
        ("user", "caller", " What is"),
        ("model", "agent", " Mm-hmm."),
        ("user", "caller", " the capital?"),
    ]:
        if transcript_id not in service._transcript_sources:
            await service._handle_server_event(
                llm.events.TranscriptStartEvent(
                    event_type="output.transcript.start",
                    source=source,
                    transcript_id=transcript_id,
                )
            )
        await service._handle_server_event(
            llm.events.TranscriptDeltaEvent(
                event_type="output.transcript.delta",
                transcript_id=transcript_id,
                text=text,
                transcription_type="final",
            )
        )
    for transcript_id in ("caller", "agent"):
        await service._handle_server_event(
            llm.events.TranscriptStopEvent(
                event_type="output.transcript.stop", transcript_id=transcript_id
            )
        )
    assert [
        (type(frame), frame.metadata["duplex_transcript_id"], frame.text)
        for call in push.await_args_list
        if isinstance(
            frame := call.args[0],
            (InterimTranscriptionFrame, TTSTextFrame, TranscriptionFrame),
        )
    ] == [
        (InterimTranscriptionFrame, "caller", " What is"),
        (TTSTextFrame, "agent", " Mm-hmm."),
        (InterimTranscriptionFrame, "caller", " What is the capital?"),
        (TranscriptionFrame, "caller", " What is the capital?"),
    ]
