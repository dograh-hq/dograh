"""Exercise the Google Realtime catalog and Duplex session without provider access."""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import InputAudioRawFrame, TTSSpeakFrame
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
        assert "Welcome!" in bodies[0]["system_instruction"]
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
    assert "Welcome back." in body["system_instruction"]
    assert "Duplicate" not in body["system_instruction"]
    service._run_session.assert_awaited_once()
