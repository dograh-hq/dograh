"""Dograh opening, playback and node changes for Gemini Live Duplex."""

import json
import re
import time
from uuid import uuid4

from api.services.pipecat.realtime.conversation import RealtimeConversationMixin
from pipecat.audio.utils import is_silence
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState
from pipecat.frames.frames import (
    InterimTranscriptionFrame,
    SpeechOutputAudioRawFrame,
    TranscriptionFrame,
    TTSTextFrame,
)
from pipecat.processors.aggregators import async_tool_messages
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.google.gemini_live_interactions.llm import (
    INPUT_SAMPLE_RATE,
    GeminiLiveInteractionsLLMService,
)
from pipecat.services.llm_service import LLMService

# Match a direct opening directive only. Examples and quoted text elsewhere
# in the workflow must not be interpreted as the caller's opening line.
_OPENING_LINE = re.compile(
    r"(?im)^(?P<lead>[ \t]*(?:[-*] )?(?:(?:start|begin|open) (?:the (?:call|conversation) )?by saying|(?:first message|opening line|greeting):)\s*)"
    r'(?:"(?P<plain>[^"\n]+)"|“(?P<curly>[^”\n]+)”)'
)


def _opening_prompt(prompt: str, greeting: str | None) -> str:
    """Keep the workflow's wording and give Duplex one opening instruction."""
    match = _OPENING_LINE.search(prompt)
    if not greeting and match:
        greeting = match["plain"] or match["curly"]
    if not greeting:
        return "Speak first. Follow the workflow's opening instructions.\n\n" + prompt

    # A whole dialogue-like quote can be interpreted as speech from the
    # silent caller. Short consecutive phrases steer the model more reliably.
    phrases = re.split(r"(?<=[!?。！？])\s+|(?<=\.)\s+(?=[A-Z])", greeting.strip())
    line = " followed immediately by ".join(
        json.dumps(phrase, ensure_ascii=False) for phrase in phrases
    )
    if match:
        prompt = prompt[: match.start()] + match["lead"] + line + prompt[match.end() :]
    else:
        prompt = f"{prompt}\n\nStart by saying {line}."
    return (
        "Speak first. Deliver the opening line specified in your instructions "
        "exactly once, then wait for a reply.\n\n" + prompt
    )


class DograhGeminiDuplexLLMService(
    RealtimeConversationMixin, GeminiLiveInteractionsLLMService
):
    """Let Google manage overlapping speech while Dograh controls workflow tools."""

    # Live Duplex accepts continuous audio but no mid-session text turns.
    supports_idle_reminder = False

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._opening_instruction = ""
        self._requested_greeting = None
        self._spoken_greeting = None
        self._playback_until = 0.0
        self._start_caption_session()
        self._pending_user_starts = {}
        self._attached_socket = None
        self._session_tools = None
        # The upstream warning about omitted history does not apply here.
        self._warned_context_messages = True

    def _start_caption_session(self):
        # Provider transcript IDs are local to one interaction. A fresh node
        # can reuse them while captions from the old node are still visible.
        self._caption_session = uuid4().hex
        self._opening_vad = SileroVADAnalyzer(
            params=VADParams(start_secs=0.064, min_volume=0)
        )
        self._opening_vad.set_sample_rate(INPUT_SAMPLE_RATE)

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

    async def _handle_transcript_start(self, evt):
        # Google can emit a caller transcript during opening silence. Delay
        # the turn boundary too, so a phantom turn cannot trigger the workflow.
        if evt.source == "user" and self._opening_vad is not None:
            self._pending_user_starts[evt.transcript_id] = evt
            return
        await super()._handle_transcript_start(evt)

    async def _handle_transcript_delta(self, evt):
        if evt.transcript_id in self._pending_user_starts:
            if self._opening_vad is not None:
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
        prepared = await self._prepare_audio_frame(
            frame, sample_rate=INPUT_SAMPLE_RATE, resampler=self._resampler
        )

        # Use speech detection only to validate the first caller caption.
        # Background noise crosses Pipecat's PCM silence threshold on WebRTC.
        # Never gate the mic, cut playback or take over Google's turn detection.
        vad = self._opening_vad
        if (
            vad is not None
            and prepared.audio
            and await vad.analyze_audio(prepared.audio) == VADState.SPEAKING
            and vad is self._opening_vad
        ):
            self._opening_vad = None
            await vad.cleanup()
        return prepared

    async def _handle_initial_greeting(self, context, greeting_text):
        self._requested_greeting = greeting_text
        await self._handle_context(context)

    async def _open_after_prerecorded_greeting(self, transcript):
        self._spoken_greeting = transcript
        self._opening_instruction = (
            "The caller has already heard the greeting. Wait for them to speak."
        )
        await self._handle_context(self._context)

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        if isinstance(frame, TTSTextFrame) and self._model_turn:
            frame.metadata["duplex_transcript_id"] = (
                f"{self._caption_session}:{self._model_turn}"
            )
        elif isinstance(frame, (InterimTranscriptionFrame, TranscriptionFrame)) and (
            transcript_id := getattr(frame.result, "transcript_id", None)
        ):
            frame.metadata["duplex_transcript_id"] = (
                f"{self._caption_session}:{transcript_id}"
            )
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
        self._handled_initial_context = True
        await super()._handle_context(context)

    async def _create_body(self):
        # Duplex accepts history only when creating the interaction. Keep
        # spoken turns separate from instructions and omit stale tool calls.
        body = await super()._create_body()
        self._session_tools = body.get("tools", [])
        prompt = body.get("system_instruction", "")
        if self._session_tools:
            # Duplex can interpret workflow destinations as outside resources.
            # Supply the actual routing conditions without exposing tool output.
            routes = [
                f"- {tool['name']}: {tool.get('description', '')}"
                for tool in self._session_tools
                if tool.get("name") and self._function_is_node_transition(tool["name"])
            ]
            guidance = (
                "Follow the workflow instructions when using available tools. "
                "Wait for the result before confirming an action."
            )
            if routes:
                guidance += (
                    "\nThese functions navigate this conversation. Call the matching "
                    "function immediately when its condition is met:\n"
                    + "\n".join(routes)
                )
            prompt = guidance + "\n\n" + prompt
        if self._opening_instruction:
            # Recorded greetings and node changes must not start another opener.
            prompt = "\n\n".join(filter(None, [prompt, self._opening_instruction]))
        else:
            prompt = _opening_prompt(prompt, self._requested_greeting)
        if "Model backchannel frequency:" not in prompt:
            prompt += (
                "\n\nKeep replies concise. Listen while speaking, acknowledge longer "
                "thoughts briefly, and yield when the caller changes direction."
                "\n\nModel backchannel frequency: HIGH."
            )
        body["system_instruction"] = prompt
        history = []
        calls = {}
        for message in self._context.get_messages():
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            text = message.get("content")
            if role == "assistant":
                for call in message.get("tool_calls") or []:
                    if call.get("id") and call.get("function"):
                        calls[call["id"]] = call["function"]
            elif role in ("tool", "developer"):
                # Pipecat stores synchronous results as tool messages and
                # asynchronous completions as developer messages.
                payload = async_tool_messages.parse_message(message)
                if payload and payload.kind != "final":
                    continue
                call_id = (
                    payload.tool_call_id if payload else message.get("tool_call_id")
                )
                result = payload.result if payload else text
                if role == "developer" and not payload:
                    continue
                if call_id not in calls or result in (None, "IN_PROGRESS", "CANCELLED"):
                    continue
                function = calls.pop(call_id)
                arguments = function.get("arguments") or {}
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except ValueError:
                        continue
                if not function.get("name") or not isinstance(arguments, dict):
                    continue
                if not isinstance(result, str):
                    result = json.dumps(result, ensure_ascii=False)
                history.extend(
                    [
                        {
                            "type": "function_call",
                            "id": call_id,
                            "name": function["name"],
                            "arguments": arguments,
                        },
                        {
                            "type": "function_result",
                            "call_id": call_id,
                            "name": function["name"],
                            "result": [{"type": "text", "text": result}],
                        },
                    ]
                )
                continue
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
        self._requested_greeting = None
        if self._opening_vad is not None:
            await self._opening_vad.cleanup()
        self._start_caption_session()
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
        if self._opening_vad is not None:
            await self._opening_vad.cleanup()
            self._opening_vad = None
        await super().cleanup()

    async def run_function_calls(self, function_calls):
        await self._workflow_tool_deferral.submit(
            function_calls,
            speaking=self._workflow_bot_is_speaking,
            dispatch=super().run_function_calls,
        )
