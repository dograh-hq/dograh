"""Dograh opening, playback and node changes for Gemini Live Duplex."""

import time

from api.services.pipecat.realtime.conversation import RealtimeConversationMixin
from pipecat.audio.utils import is_silence
from pipecat.frames.frames import (
    InterimTranscriptionFrame,
    SpeechOutputAudioRawFrame,
    TranscriptionFrame,
    TTSTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection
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
        self._spoken_greeting = None
        self._playback_until = 0.0
        self._received_audio = False
        self._pending_user_starts = {}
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

    async def _send_audio(self, pcm):
        # Include only PCM actually sent to Google after mute and resampling.
        if not self._received_audio and pcm and not is_silence(pcm):
            self._received_audio = True
        await super()._send_audio(pcm)

    async def _handle_transcript_start(self, evt):
        # Google can emit a caller transcript during opening silence. Delay
        # the turn boundary too, so a phantom turn cannot trigger the workflow.
        if evt.source == "user" and not self._received_audio:
            self._pending_user_starts[evt.transcript_id] = evt
            return
        await super()._handle_transcript_start(evt)

    async def _handle_transcript_delta(self, evt):
        if evt.transcript_id in self._pending_user_starts:
            if not self._received_audio:
                return
            # Genuine speech can continue under the same transcript id.
            await super()._handle_transcript_start(
                self._pending_user_starts.pop(evt.transcript_id)
            )
        await super()._handle_transcript_delta(evt)

    async def _handle_transcript_stop(self, evt):
        if self._pending_user_starts.pop(evt.transcript_id, None) is None:
            await super()._handle_transcript_stop(evt)

    async def _prepare_user_audio(self, frame):
        return await self._prepare_audio_frame(
            frame, sample_rate=INPUT_SAMPLE_RATE, resampler=self._resampler
        )

    async def _handle_initial_greeting(self, context, greeting_text):
        # Duplex can infer a caller turn from a literal script even with silent
        # input. Let the live voice open using the workflow's persona instead.
        await self._handle_context(context)

    async def _open_after_prerecorded_greeting(self, transcript):
        self._spoken_greeting = transcript
        self._opening_instruction = (
            "The caller has already heard the greeting. Wait for them to speak."
        )
        await self._handle_context(self._context)

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        if isinstance(frame, TTSTextFrame) and self._model_turn:
            frame.metadata["duplex_transcript_id"] = self._model_turn
        elif isinstance(frame, (InterimTranscriptionFrame, TranscriptionFrame)) and (
            transcript_id := getattr(frame.result, "transcript_id", None)
        ):
            frame.metadata["duplex_transcript_id"] = transcript_id
        if isinstance(frame, SpeechOutputAudioRawFrame):
            # Google can send continuous PCM faster than playback. Discard
            # only excess silence.
            now = time.monotonic()
            if self._playback_until - now >= 0.25 and is_silence(frame.audio):
                return
            self._playback_until = (
                max(now, self._playback_until) + frame.num_frames / frame.sample_rate
            )
        await super().push_frame(frame, direction)

    async def _handle_context(self, context):
        if context is None:
            return
        if not self._handled_initial_context and not self._opening_instruction:
            self._opening_instruction = (
                "You are the first speaker. Begin the call immediately with a "
                "friendly greeting and a short offer to help. The caller is listening silently."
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
        prompt = body.get("system_instruction", "")
        if "Model backchannel frequency:" not in prompt:
            body["system_instruction"] = prompt + (
                "\n\nKeep replies short. Listen while speaking, acknowledge the caller "
                "briefly as they think aloud, and yield when they change direction."
                "\n\nModel backchannel frequency: HIGH."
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
        if self._spoken_greeting:
            greeting = {
                "type": "model_output",
                "content": [{"type": "text", "text": self._spoken_greeting}],
            }
            if not history or history[-1] != greeting:
                history.append(greeting)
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
        self._spoken_greeting = None
        self._pending_user_starts.clear()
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
