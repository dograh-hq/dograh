"""Dograh opening, playback and node changes for Gemini Live Duplex."""

from api.services.pipecat.realtime.conversation import RealtimeConversationMixin
from api.services.pipecat.realtime.static_greeting import format_static_greeting_prompt
from pipecat.services.google.gemini_live_interactions.llm import (
    INPUT_SAMPLE_RATE,
    GeminiLiveInteractionsLLMService,
)
from pipecat.services.llm_service import LLMService


class DograhGeminiDuplexLLMService(
    RealtimeConversationMixin, GeminiLiveInteractionsLLMService
):
    """Let Google manage overlapping speech while Dograh controls workflow tools."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._opening_instruction = ""
        self._attached_socket = None
        self._session_tools = None
        # The upstream warning about omitted history does not apply here.
        self._warned_context_messages = True

    @property
    def opening_input_ready(self) -> bool:
        return (
            self._websocket is not None
            and self._attached_socket is self._websocket
            and not self._closing
        )

    async def _handle_server_event(self, evt):
        if evt.event_type == "interaction.connected":
            self._attached_socket = self._websocket
        await super()._handle_server_event(evt)

    async def _prepare_user_audio(self, frame):
        return await self._prepare_audio_frame(
            frame, sample_rate=INPUT_SAMPLE_RATE, resampler=self._resampler
        )

    async def _handle_initial_greeting(self, context, greeting_text):
        self._opening_instruction = format_static_greeting_prompt(greeting_text)
        await self._handle_context(context)

    async def _open_after_prerecorded_greeting(self, transcript):
        self._opening_instruction = (
            "The caller has already heard the greeting. Wait for them to speak."
        )
        if transcript:
            self._opening_instruction += f" The greeting was: {transcript}"
        await self._handle_context(self._context)

    async def _handle_context(self, context):
        if context is None:
            return
        if not self._handled_initial_context and not self._opening_instruction:
            self._opening_instruction = (
                "Start the conversation now and greet the caller."
            )
        self._handled_initial_context = True
        await super()._handle_context(context)

    async def _create_body(self):
        # Duplex accepts history only when creating the interaction. Keep
        # spoken turns separate from instructions and omit stale tool calls.
        body = await super()._create_body()
        self._session_tools = body.get("tools", [])
        if self._opening_instruction:
            body["system_instruction"] = "\n\n".join(
                filter(
                    None, [body.get("system_instruction"), self._opening_instruction]
                )
            )
        history = []
        for message in self._context.get_messages():
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            text = message.get("content")
            if (
                role not in ("user", "assistant")
                or not isinstance(text, str)
                or not text.strip()
            ):
                continue
            history.append(
                {
                    "type": "user_input" if role == "user" else "model_output",
                    "content": [{"type": "text", "text": text}],
                }
            )
        if history:
            body.update(input=history, input_mode="silent")
        return body

    async def _update_settings(self, delta):
        # The engine updates context.tools before applying each node prompt.
        # A live session cannot replace its system instruction in place.
        changed = await LLMService._update_settings(self, delta)
        if not self._started or self._closing:
            return changed
        tools = self.get_llm_adapter().from_standard_tools(self._context.tools)
        if not changed and (tools or []) == self._session_tools:
            return changed
        await self._complete_interaction(wait=False)
        await self._shutdown()
        # A terminal frame may have arrived while the old socket was closing.
        if self._workflow_tool_deferral.closed:
            return changed
        self._reset_workflow_playback_on_disconnect()
        self._transcript_sources.clear()
        self._transcript_text.clear()
        self._completed.clear()
        self._interaction_id = None
        self._attached_socket = None
        self._opening_instruction = (
            "Continue the conversation without greeting the caller again."
        )
        self._started = self._closing = False
        await self._handle_context(self._context)
        return changed

    async def cleanup(self):
        # A stopped worker may be cleaned up without an EndFrame or CancelFrame.
        if self._session_task is not None:
            await self._complete_interaction(wait=False)
            await self._shutdown()
        await super().cleanup()

    async def run_function_calls(self, function_calls):
        await self._workflow_tool_deferral.submit(
            function_calls,
            speaking=self._workflow_bot_is_speaking,
            dispatch=super().run_function_calls,
        )
