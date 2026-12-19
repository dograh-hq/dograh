"""Exercise the Google Realtime catalog and Duplex session without provider access."""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.vad_analyzer import VADState
from pipecat.frames.frames import (
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    SpeechOutputAudioRawFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSTextFrame,
)
from pipecat.processors.aggregators import async_tool_messages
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
from api.services.workflow.pipecat_engine_custom_tools import get_function_schema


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
@pytest.mark.parametrize("spoke_before_transition", [True, False])
async def test_duplex_opens_once_masks_audio_and_reseeds_on_transition(
    monkeypatch, spoke_before_transition
):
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
    push = AsyncMock()
    monkeypatch.setattr(llm.GeminiLiveInteractionsLLMService, "push_frame", push)
    service.broadcast_frame = AsyncMock()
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
        push.assert_not_awaited()
        assert bodies[0]["system_instruction"].count("Welcome!") == 1
        assert bodies[0]["system_instruction"].startswith("Speak first.")
        assert "input" not in bodies[0]
        assert "input_mode" not in bodies[0]
        assert (
            bodies[0]["generation_config"]["speech_config"][0]["voice"]
            == service._settings.voice
        )
        await service.process_frame(
            TTSSpeakFrame("Duplicate"), FrameDirection.DOWNSTREAM
        )
        assert len(bodies) == 1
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
        service._user_is_muted = False

        async def send_caption(text):
            await service._handle_server_event(
                llm.events.TranscriptStartEvent(
                    event_type="output.transcript.start",
                    source="user",
                    transcript_id="1",
                )
            )
            await service._handle_server_event(
                llm.events.TranscriptDeltaEvent(
                    event_type="output.transcript.delta",
                    transcript_id="1",
                    text=text,
                    transcription_type="final",
                )
            )
            await service._handle_server_event(
                llm.events.TranscriptStopEvent(
                    event_type="output.transcript.stop", transcript_id="1"
                )
            )

        opening_vad = service._opening_vad
        opening_vad.analyze_audio = AsyncMock(return_value=VADState.SPEAKING)

        async def speak(text):
            await service._send_user_audio(frame)
            await send_caption(text)
            caption = push.await_args.args[0]
            assert isinstance(caption, TranscriptionFrame)
            assert caption.text == text
            assert (
                caption.metadata["duplex_transcript_id"]
                == f"{service._caption_session}:1"
            )

        first_session = service._caption_session
        if spoke_before_transition:
            await speak("I need support.")
            assert service._opening_vad is None
        sockets[1].connected.set()
        await service._update_settings(LLMSettings(system_instruction="Second node"))
        await asyncio.wait_for(service.wait_for_input_ready(), 2)
        push.reset_mock()
        service.broadcast_frame.reset_mock()
        assert service._caption_session > first_session
        if spoke_before_transition:
            assert service._opening_vad is None
        else:
            assert service._opening_vad is opening_vad
            await send_caption("Phantom caller")
            push.assert_not_awaited()
            service.broadcast_frame.assert_not_awaited()
        await speak("Thank you.")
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
    long_speech = SpeechOutputAudioRawFrame(
        audio=b"\x00\x10" * 24000, sample_rate=24000, num_channels=1
    )
    await service.push_frame(long_speech)
    await service.push_frame(silence)
    await service.push_frame(speech)
    assert [
        c.args[0]
        for c in push.await_args_list
        if isinstance(c.args[0], SpeechOutputAudioRawFrame)
    ] == [silence, long_speech, speech]


@pytest.mark.asyncio
async def test_duplex_interleaved_transcripts_keep_speaker_and_id(monkeypatch):
    service = create("gemini-live-duplex-1")
    push = AsyncMock()
    monkeypatch.setattr(llm.GeminiLiveInteractionsLLMService, "push_frame", push)
    service.broadcast_frame = AsyncMock()
    service._restart_model_turn_timer = AsyncMock()
    # A startup click followed by mic noise is not a caller turn.
    noise = InputAudioRawFrame(
        audio=b"\xbd\x00" + b"\x06\x00" * 511, sample_rate=16000, num_channels=1
    )
    for _ in range(6):
        assert (await service._prepare_user_audio(noise)).audio == noise.audio
    await service._handle_server_event(
        llm.events.TranscriptStartEvent(
            event_type="output.transcript.start", source="user", transcript_id="caller"
        )
    )
    await service._handle_server_event(
        llm.events.TranscriptDeltaEvent(
            event_type="output.transcript.delta",
            transcript_id="caller",
            text="Phantom greeting",
            transcription_type="final",
        )
    )
    service.broadcast_frame.assert_not_awaited()
    push.assert_not_awaited()
    service._opening_vad.analyze_audio = AsyncMock(return_value=VADState.SPEAKING)
    await service._prepare_user_audio(noise)
    assert service._opening_vad is None
    for source, transcript_id, text in [
        ("user", "caller", " What is"),
        ("model", "agent", " Mm-hmm."),
        ("user", "caller", " the capital?"),
    ]:
        if source == "model":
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
    caller = f"{service._caption_session}:caller"
    agent = f"{service._caption_session}:agent"
    assert [
        (type(frame), frame.metadata["duplex_transcript_id"], frame.text)
        for call in push.await_args_list
        if isinstance(
            frame := call.args[0],
            (InterimTranscriptionFrame, TTSTextFrame, TranscriptionFrame),
        )
    ] == [
        (InterimTranscriptionFrame, caller, " What is"),
        (TTSTextFrame, agent, " Mm-hmm."),
        (InterimTranscriptionFrame, caller, " What is the capital?"),
        (TranscriptionFrame, caller, " What is the capital?"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_duplex_reseeds_completed_tool_results_only(asynchronous):
    service = create("gemini-live-duplex-1")
    context = LLMContext()
    service._context = context
    for key in ["lookup", "pending", "cancelled"]:
        context.add_message(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": key,
                        "function": {
                            "name": "check_appointment",
                            "arguments": '{"day":"Monday"}',
                        },
                    }
                ],
            }
        )
        if asynchronous:
            context.add_message(async_tool_messages.build_started_message(key))
            if key != "pending":
                context.add_message(
                    async_tool_messages.build_final_result_message(
                        key, "Tuesday" if key == "lookup" else "CANCELLED"
                    )
                )
        else:
            context.add_message(
                {
                    "role": "tool",
                    "tool_call_id": key,
                    "content": {
                        "lookup": "Tuesday",
                        "pending": "IN_PROGRESS",
                        "cancelled": "CANCELLED",
                    }[key],
                }
            )
    body = await service._create_body()
    assert body["input_mode"] == "silent"
    assert body["input"] == [
        {
            "type": "function_call",
            "id": "lookup",
            "name": "check_appointment",
            "arguments": {"day": "Monday"},
        },
        {
            "type": "function_result",
            "call_id": "lookup",
            "name": "check_appointment",
            "result": [{"type": "text", "text": "Tuesday"}],
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("static_text", [None, "Welcome back! What can I do for you?"])
async def test_duplex_preserves_one_scripted_opening_and_other_instructions(
    static_text,
):
    service = create("gemini-live-duplex-1")
    service._run_session = AsyncMock()
    service.create_task = lambda coro, name: asyncio.create_task(coro, name=name)
    persona = (
        'If the caller says "Sorry? What?", repeat the last answer.\n'
        '### Flow\nStart by saying "Hey There! How can I help you today?". Be polite.'
    )
    await service._update_settings(LLMSettings(system_instruction=persona))
    context = LLMContext()
    if static_text:
        await service._handle_initial_greeting(context, static_text)
    else:
        await service._handle_context(context)
    await service._session_task
    body = await service._create_body()
    prompt = body["system_instruction"]
    assert 'If the caller says "Sorry? What?", repeat the last answer.' in prompt
    assert "Be polite." in prompt
    assert "friendly greeting" not in prompt
    assert prompt.count("Start by saying") == 1
    if static_text:
        assert (
            '"Welcome back!" followed immediately by "What can I do for you?"' in prompt
        )
        assert "Hey There!" not in prompt
    else:
        assert (
            '"Hey There!" followed immediately by "How can I help you today?"' in prompt
        )
    assert "input" not in body
    assert service._settings.system_instruction == persona


@pytest.mark.asyncio
async def test_duplex_routes_only_declared_transitions():
    service = create("gemini-live-duplex-1")
    service._context = LLMContext()
    service.register_function("route", AsyncMock(), is_node_transition=True)
    service.register_function("lookup", AsyncMock())
    service._context.set_tools(
        ToolsSchema(
            standard_tools=[
                get_function_schema("route", "Go to the main agenda when asked."),
                get_function_schema("lookup", "Look up an appointment."),
            ]
        )
    )
    prompt = (await service._create_body())["system_instruction"]
    assert "- route: Go to the main agenda when asked." in prompt
    assert "- lookup:" not in prompt
    service._context.set_tools(ToolsSchema(standard_tools=[]))
    assert "main agenda" not in (await service._create_body())["system_instruction"]


@pytest.mark.asyncio
async def test_duplex_guidance_precedes_default_marker_and_respects_custom_frequency():
    service = create("gemini-live-duplex-1")
    service._context = LLMContext()
    prompt = (await service._create_body())["system_instruction"]
    assert "Keep replies concise. Listen while speaking" in prompt
    assert "yield when the caller changes direction." in prompt
    assert prompt.endswith("\n\nModel backchannel frequency: HIGH.")

    custom = "Keep pauses quiet.\n\nModel backchannel frequency: LOW."
    await service._update_settings(LLMSettings(system_instruction=custom))
    prompt = (await service._create_body())["system_instruction"]
    assert prompt.endswith(custom)
    assert prompt.count("Model backchannel frequency:") == 1
