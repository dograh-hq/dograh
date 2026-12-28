"""OpenAI Responses streaming with Dograh's voice workflow tool handling."""

from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseFunctionToolCall,
    ResponseIncompleteEvent,
    ResponseOutputItemAddedEvent,
    ResponseReasoningItem,
    ResponseTextDeltaEvent,
)

from api.services.pipecat.spoken_tool_call_guard import SpokenToolCallGuard
from api.services.pipecat.spoken_tool_calls import SpokenToolCallMixin
from api.services.pipecat.tool_history import ToolHistoryAdapterMixin
from pipecat.adapters.llm.services.open_ai_responses_adapter import (
    OpenAIResponsesLLMAdapter,
)
from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    Frame,
    FunctionCallsFromLLMInfoFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.openai.responses.llm import (
    OpenAIResponsesHttpLLMService,
    OpenAIResponsesLLMSettings,
)
from pipecat.utils.text.alnum_utils import has_alnum
from pipecat.utils.tracing.service_decorators import traced_llm
from pipecat.utils.types import assert_given, is_given


class DograhOpenAIResponsesLLMAdapter(
    ToolHistoryAdapterMixin, OpenAIResponsesLLMAdapter
):
    """Render prior actions before converting messages into Responses input items."""


class DograhOpenAIResponsesLLMService(
    SpokenToolCallMixin, OpenAIResponsesHttpLLMService
):
    """Keep Pipecat's Responses adapter, request settings and HTTP client.

    The upstream event loop dispatches tools immediately. Voice workflows
    need to filter spoken tool syntax and defer transitions until playback.
    """

    adapter_class = DograhOpenAIResponsesLLMAdapter
    _settings: OpenAIResponsesLLMSettings

    async def cleanup(self) -> None:
        try:
            await super().cleanup()
        finally:
            # The pinned Pipecat predates client cleanup in upstream #6947.
            if not self._client.is_closed():
                await self._client.close()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, BotStoppedSpeakingFrame):
            await self._run_pending_node_transition_function_calls(frame)
        await super().process_frame(frame, direction)

    async def _workflow_params(self, context: LLMContext) -> dict:
        invocation = await self.get_llm_adapter().get_llm_invocation_params(
            context, system_instruction=assert_given(self._settings.system_instruction)
        )
        params = self._build_response_params(invocation)
        if not params.get("tools"):
            return params
        # Preserve optional workflow arguments. Responses otherwise promotes
        # compatible schemas to strict mode, making every field required.
        for tool in params.get("tools", []):
            if tool["type"] == "function" and tool.get("strict") is None:
                tool["strict"] = False
        choice = context.tool_choice
        if isinstance(choice, dict) and choice["type"] == "function":
            params["tool_choice"] = {
                "type": "function",
                "name": choice["function"]["name"],
            }
        elif is_given(choice):
            params["tool_choice"] = choice
        return params

    async def _stream_response(
        self, params: dict, guard: SpokenToolCallGuard
    ) -> tuple[Response, str] | None:
        """Stream speech immediately and keep tool dispatch behind response.completed."""
        await self.start_ttfb_metrics()
        text = ""
        async with await self._create_stream(params) as stream:
            async for event in stream:
                if isinstance(event, ResponseTextDeltaEvent):
                    await self.stop_ttfb_metrics()
                    clean = guard.feed(event.delta)
                    if clean:
                        text += clean
                        await self._push_llm_text(clean)
                elif isinstance(event, ResponseOutputItemAddedEvent):
                    await self.stop_ttfb_metrics()
                    if isinstance(event.item, ResponseFunctionToolCall):
                        await self.stop_ttfat_metrics()
                elif isinstance(event, ResponseCompletedEvent):
                    response = event.response
                    await self._report_usage(response.usage)
                    self._full_model_name = response.model
                    tail = guard.finish()
                    if tail:
                        await self._push_llm_text(tail)
                    return response, text + tail
                elif isinstance(event, (ResponseFailedEvent, ResponseIncompleteEvent)):
                    await self._report_usage(event.response.usage)
                    detail = event.response.error or event.response.incomplete_details
                    await self.push_error(error_msg=f"LLM response error: {detail}")
                    return None
                elif isinstance(event, ResponseErrorEvent):
                    await self.push_error(
                        error_msg=f"Responses API error: {event.message}"
                    )
                    return None

        await self.push_error(error_msg="OpenAI response stream ended early")
        return None

    @traced_llm
    async def _process_context(self, context: LLMContext) -> None:
        self._log_llm_response(context)
        generation = self._begin_tool_response()
        advertised, choice = context.tools, context.tool_choice
        guard = self._new_spoken_tool_guard(advertised)
        params = await self._workflow_params(context)
        result = await self._stream_response(params, guard)
        if result is None:
            return
        response, text = result
        # A stream can fail after output_item.done. Only a completed response
        # may contribute reasoning to later turns or supply calls to execute.
        native = {}
        for item in response.output:
            if isinstance(item, ResponseReasoningItem):
                if (
                    not self._tool_response_interrupted
                    and generation == self._tool_response_generation
                ):
                    await self._append_reasoning_message(
                        item.id,
                        [s.model_dump() for s in item.summary or []],
                        item.encrypted_content,
                    )
            elif isinstance(item, ResponseFunctionToolCall):
                native[item.call_id] = item.model_dump()
        calls = self._process_function_calls(context, native)
        calls.extend(
            self._recover_spoken_tool_calls(
                guard,
                context=context,
                advertised=advertised,
                tool_choice=choice,
                generation=generation,
                native_names={call.function_name for call in calls},
                completed=True,
            )
        )
        if calls:
            await self.push_frame(FunctionCallsFromLLMInfoFrame(function_calls=calls))
            await self._run_or_defer_function_calls(
                calls, text_generated=has_alnum(text), response_generation=generation
            )
        elif not text.strip():
            await self._report_empty_response(
                response.id, [item.model_dump() for item in response.output]
            )
