"""Dograh subclass of pipecat's OpenAI Realtime LLM service.

Layers Dograh engine integration quirks onto upstream-pristine
:class:`OpenAIRealtimeLLMService`. Substantially smaller than the Gemini
subclass because OpenAI Realtime supports runtime ``session.update`` for
both ``system_instruction`` and tools, so node changes do not require a
reconnect.

Adds:

- **One playback scope per response**, including duplicate item events and
  late output after cancellation.
- **Silent audio while muted** via ``UserMuteStarted/StoppedFrame``.
- **TTSSpeakFrame as initial-response trigger** so the engine's greeting
  flow kicks off the bot's first response.
- **Silent session setup after a recorded greeting**, which the engine plays
  straight to the transport instead of routing through the model.
- **One-off LLMMessagesAppendFrame handling** for ephemeral realtime prompts
  like user-idle checks, without mutating Dograh's local ``LLMContext``.
- **Workflow-control deferral** so a lone transition waits for playback while
  ordinary tools and mixed batches run immediately.
- **finalized=True on TranscriptionFrame** because every OpenAI
  transcription via the ``completed`` event is final by construction.
"""

import json
from typing import Any

from loguru import logger

from api.services.pipecat.realtime.connection import BackgroundConnectionMixin
from api.services.pipecat.realtime.conversation import (
    RealtimeConversationMixin,
    opening_request,
)
from api.services.pipecat.realtime.response_lifecycle import (
    RealtimeResponseLifecycleMixin,
    response_event,
)
from api.services.pipecat.realtime.static_greeting import format_static_greeting_prompt
from pipecat.frames.frames import (
    Frame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    TranscriptionFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import FunctionCallFromLLM
from pipecat.services.openai.realtime import events
from pipecat.services.openai.realtime.llm import (
    OPENAI_SAMPLE_RATE,
    OpenAIRealtimeLLMService,
)
from pipecat.utils.time import time_now_iso8601


class DograhOpenAIRealtimeLLMService(
    BackgroundConnectionMixin,
    RealtimeConversationMixin,
    RealtimeResponseLifecycleMixin,
    OpenAIRealtimeLLMService,
):
    """OpenAI Realtime with Dograh engine integration quirks. See module docstring."""

    # Tool responses can span several assistant items and playback gaps.
    _workflow_tools_follow_voice_response = False

    @property
    def opening_input_ready(self) -> bool:
        return bool(
            self._api_session_ready
            and self._pending_prerecorded_greeting is None
            and self._pending_initial_greeting_text is None
        )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Track bot speech locally so workflow-control calls can wait until the
        # bot has finished speaking without delaying ordinary tools.
        self._pending_initial_greeting_text: str | None = None
        # A recorded greeting can open the conversation before the API session
        # is ready; its seed then waits for session.updated. Kept separate from
        # the text-greeting slot because the transcript may be None while the
        # open itself is still pending.
        self._pending_prerecorded_greeting: tuple[str | None] | None = None

    # ------------------------------------------------------------------
    # Provider frames: ephemeral prompts and tool-call deferral
    # ------------------------------------------------------------------

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, LLMMessagesAppendFrame):
            await self._handle_messages_append(frame)
            return
        await super().process_frame(frame, direction)

    def _handle_unknown_server_event(self, message):
        """Provider extensions can consume events outside the Realtime schema."""

    async def _receive_task_handler(self):
        """Dispatch response.created as well as the pinned upstream events.

        The pinned OpenAI receive loop parses but ignores response.created.
        Keep its dispatch/error behavior, adding the lifecycle callback needed
        to pair speech by response ID instead of assistant item announcements.
        """
        assert self._websocket is not None
        handlers = {
            "session.created": self._handle_evt_session_created,
            "session.updated": self._handle_evt_session_updated,
            "response.created": self._handle_evt_response_created,
            "response.output_item.added": self._handle_evt_conversation_item_added,
            "response.output_audio.delta": self._handle_evt_audio_delta,
            "conversation.item.added": self._handle_evt_conversation_item_added,
            "conversation.item.done": self._handle_evt_conversation_item_done,
            "conversation.item.input_audio_transcription.delta": self._handle_evt_input_audio_transcription_delta,
            "conversation.item.input_audio_transcription.completed": self.handle_evt_input_audio_transcription_completed,
            "conversation.item.retrieved": self._handle_conversation_item_retrieved,
            "response.done": self._handle_evt_response_done,
            "input_audio_buffer.speech_started": self._handle_evt_speech_started,
            "input_audio_buffer.speech_stopped": self._handle_evt_speech_stopped,
            "response.output_text.delta": self._handle_evt_text_delta,
            "response.output_audio_transcript.delta": self._handle_evt_audio_transcript_delta,
            "response.function_call_arguments.done": self._handle_evt_function_call_arguments_done,
        }
        async for message in self._websocket:
            evt = events.parse_server_event(message)
            if evt is None:
                self._handle_unknown_server_event(message)
                continue
            if handler := handlers.get(evt.type):
                await handler(evt)
            elif evt.type == "error":
                if not await self._maybe_handle_evt_retrieve_conversation_item_error(
                    evt
                ):
                    if evt.error.code in (
                        "response_cancel_not_active",
                        "conversation_already_has_active_response",
                    ):
                        logger.debug(f"{self} {evt.error.message}")
                    else:
                        await self._handle_evt_error(evt)
                        return

    async def _cancel_realtime_response(self):
        await self.send_client_event(events.ResponseCancelEvent())

    async def _handle_messages_append(self, frame: LLMMessagesAppendFrame):
        """Consume a one-off append frame without mutating the local LLMContext."""
        if self._disconnecting:
            return

        if not self._api_session_ready:
            if frame.run_llm:
                logger.debug(
                    f"{self}: LLMMessagesAppendFrame received before session ready; "
                    "deferring response until the session is initialized"
                )
                self._run_llm_when_api_session_ready = True
            return

        appended_any = False
        for message in frame.messages:
            item = self._message_to_conversation_item(message)
            if item is None:
                continue
            evt = events.ConversationItemCreateEvent(item=item)
            self._messages_added_manually[evt.item.id] = True
            await self.send_client_event(evt)
            appended_any = True

        if frame.run_llm and appended_any:
            await self._send_manual_response_create()

    @opening_request
    async def _handle_context(
        self, context: LLMContext, direction: FrameDirection = FrameDirection.DOWNSTREAM
    ):
        if not self._handled_initial_context:
            if context is None:
                logger.warning(
                    f"{self}: received initial context trigger before context was set"
                )
                return
            self._handled_initial_context = True
            self._context = context
            await self._create_response()
        else:
            self._context = context
            await self._process_completed_function_calls(send_new_results=True)
            if direction == FrameDirection.UPSTREAM and self._results_awaiting_response:
                await self._create_response()

    async def _handle_initial_greeting(self, context: LLMContext, greeting_text: str):
        if context is None:
            logger.warning(
                f"{self}: received initial greeting trigger before context was set"
            )
            return

        self._handled_initial_context = True
        self._context = context
        await self._create_initial_greeting_response(greeting_text)

    @opening_request
    async def _create_initial_greeting_response(self, greeting_text: str):
        if self._disconnecting:
            return

        if not self._api_session_ready:
            self._pending_initial_greeting_text = greeting_text
            self._run_llm_when_api_session_ready = True
            return

        self._pending_initial_greeting_text = None
        await self._ensure_conversation_setup()
        await self._send_manual_response_create(
            instructions=format_static_greeting_prompt(greeting_text),
            tool_choice="none",
        )

    async def _open_after_prerecorded_greeting(self, transcript: str | None):
        """Configure the session and seed the greeting, without a response.

        The greeting is sent as its own assistant item rather than through the
        context: the realtime adapter only passes a lone *user* message
        through untouched, and packs anything else into a synthetic "this is a
        previously saved conversation" user turn that ends by telling the model
        to say it is ready to continue.
        """
        if self._disconnecting:
            return

        if not self._api_session_ready:
            self._pending_prerecorded_greeting = (transcript,)
            return

        self._pending_prerecorded_greeting = None
        await self._ensure_conversation_setup()
        if not transcript:
            return

        evt = events.ConversationItemCreateEvent(
            item=events.ConversationItem(
                type="message",
                role="assistant",
                content=[events.ItemContent(type="output_text", text=transcript)],
            )
        )
        self._messages_added_manually[evt.item.id] = True
        await self.send_client_event(evt)

    async def _ensure_conversation_setup(self):
        if not self._llm_needs_conversation_setup:
            return

        adapter = self.get_llm_adapter()
        llm_invocation_params = await adapter.get_llm_invocation_params(self._context)
        for item in llm_invocation_params["messages"]:
            evt = events.ConversationItemCreateEvent(item=item)
            self._messages_added_manually[evt.item.id] = True
            await self.send_client_event(evt)

        await self._send_session_update()
        self._llm_needs_conversation_setup = False

    @opening_request
    async def _handle_evt_session_updated(self, evt):
        self._api_session_ready = True
        if self._pending_initial_greeting_text is not None:
            greeting_text = self._pending_initial_greeting_text
            self._run_llm_when_api_session_ready = False
            await self._create_initial_greeting_response(greeting_text)
        elif self._run_llm_when_api_session_ready:
            self._run_llm_when_api_session_ready = False
            await self._create_response()
        elif self._pending_prerecorded_greeting is not None:
            await self._open_after_prerecorded_greeting(
                *self._pending_prerecorded_greeting
            )

    async def _prepare_user_audio(self, frame):
        properties = self._settings.session_properties
        audio_input = properties.audio.input if properties.audio else None
        audio_format = audio_input.format if audio_input else None
        encoding = audio_format.type if audio_format else "audio/pcm"
        # G.711 sessions carry encoded samples rather than signed PCM.
        silence_byte = {"audio/pcmu": 0xFF, "audio/pcma": 0xD5}.get(encoding, 0)
        return await self._prepare_audio_frame(
            frame,
            sample_rate=OPENAI_SAMPLE_RATE if encoding == "audio/pcm" else None,
            resampler=self._input_resampler,
            silence_byte=silence_byte,
        )

    def _message_to_conversation_item(
        self, message: dict[str, Any]
    ) -> events.ConversationItem | None:
        if not isinstance(message, dict):
            logger.warning(
                f"{self}: skipping unsupported appended message payload {message!r}"
            )
            return None

        role = message.get("role")
        if role not in {"user", "system", "developer"}:
            logger.warning(
                f"{self}: skipping unsupported appended message role {role!r}"
            )
            return None

        text = self._extract_text_content(message.get("content"))
        if not text:
            logger.warning(
                f"{self}: skipping appended message with unsupported content {message!r}"
            )
            return None

        item_role = "system" if role in {"system", "developer"} else "user"
        return events.ConversationItem(
            type="message",
            role=item_role,
            content=[events.ItemContent(type="input_text", text=text)],
        )

    @staticmethod
    def _extract_text_content(content: Any) -> str | None:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    return None
                if part.get("type") != "text":
                    return None
                text = part.get("text")
                if not isinstance(text, str):
                    return None
                parts.append(text)
            return "\n".join(parts) if parts else None
        return None

    async def _send_manual_response_create(
        self,
        *,
        instructions: str | None = None,
        tool_choice: str | None = None,
    ):
        """Trigger inference after manually appending conversation items."""
        await self.push_frame(LLMFullResponseStartFrame())
        await self.start_processing_metrics()
        await self.start_ttfb_metrics()
        await self.send_client_event(
            events.ResponseCreateEvent(
                response=events.ResponseProperties(
                    output_modalities=self._get_enabled_modalities(),
                    instructions=instructions,
                    tool_choice=tool_choice,
                )
            )
        )

    @response_event
    async def _handle_evt_function_call_arguments_done(self, evt):
        """Only a response's sole workflow-control call may wait for playback."""
        try:
            args = json.loads(evt.arguments)

            function_call_item = self._pending_function_calls.get(evt.call_id)
            if function_call_item:
                del self._pending_function_calls[evt.call_id]
                self._open_function_calls.add(evt.call_id)

                function_calls = [
                    FunctionCallFromLLM(
                        context=self._context,
                        tool_call_id=evt.call_id,
                        function_name=function_call_item.name,
                        arguments=args,
                    )
                ]

                self._workflow_tool_deferral.select_response(
                    getattr(evt, "response_id", None), collecting=True
                )
                await self._workflow_tool_deferral.submit(
                    function_calls,
                    speaking=self._workflow_bot_is_speaking,
                    dispatch=self.run_function_calls,
                )
            else:
                logger.warning(
                    f"No tracked function call found for call_id: {evt.call_id}"
                )
                logger.warning(
                    f"Available pending calls: {list(self._pending_function_calls.keys())}"
                )

        except Exception as e:
            logger.error(f"Failed to process function call arguments: {e}")

    async def _handle_evt_response_done(self, evt):
        already_finished = self._is_stale_response(evt.response.id)
        await super()._handle_evt_response_done(evt)
        if already_finished:
            return
        await self._workflow_tool_deferral.complete_response(
            evt.response.id,
            speaking=self._workflow_bot_is_speaking,
            succeeded=evt.response.status == "completed",
        )

    # ------------------------------------------------------------------
    # Transcription: broadcast with finalized=True for every
    # completed-transcription event from OpenAI.
    # ------------------------------------------------------------------

    async def handle_evt_input_audio_transcription_completed(self, evt):
        await self._call_event_handler(
            "on_conversation_item_updated", evt.item_id, None
        )
        await self.broadcast_frame(
            TranscriptionFrame,
            text=evt.transcript,
            user_id="",
            timestamp=time_now_iso8601(),
            result=evt,
            finalized=True,
        )
