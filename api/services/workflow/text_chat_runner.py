import asyncio
import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi.encoders import jsonable_encoder
from loguru import logger
from pipecat.bus.serializers.json import JSONMessageSerializer
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    FunctionCallCancelFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    LLMAssistantPushAggregationFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    SpeechBoundaryFrame,
    TextFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.run_context import set_current_org_id

from api.db import db_client
from api.enums import WorkflowRunMode, WorkflowRunState
from api.errors.failure import classify_error_frame, log_failure
from api.schemas.workflow_configurations import (
    PromptVariablesConfiguration,
    WorkflowConfigurationDefaults,
)
from api.services.configuration.registry import ServiceProviders
from api.services.configuration.run_model_configuration import (
    apply_pre_call_model_overrides,
)
from api.services.pipecat.audio_config import create_audio_config
from api.services.pipecat.pipeline_builder import create_pipeline_task
from api.services.pipecat.pipeline_metrics_aggregator import (
    PipelineMetricsAggregator,
)
from api.services.pipecat.pre_call_fetch import execute_pre_call_fetch_result
from api.services.pipecat.recording_audio_cache import create_recording_audio_fetcher
from api.services.pipecat.service_factory import (
    create_llm_service,
    get_llm_runtime_configuration,
)
from api.services.pipecat.termination_funnel_processor import is_terminal_error
from api.services.pipecat.tracing_config import (
    build_remote_parent_context,
    get_trace_url,
)
from api.services.pipecat.worker_runner import (
    run_pipeline_worker,
    wait_for_pipeline_worker_started,
)
from api.services.workflow.disposition_mapping import get_disposition_mapping
from api.services.workflow.dto import ReactFlowDTO
from api.services.workflow.initial_context import merge_external_initial_context
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow.prompt_variables import CallContextMessage
from api.services.workflow.text_chat_logs import visible_text_chat_turns
from api.services.workflow.workflow_graph import WorkflowGraph

TEXT_CHAT_CHECKPOINT_VERSION = 1
TEXT_CHAT_TURN_TIMEOUT_SECONDS = 60.0
TEXT_CHAT_IDLE_SETTLE_SECONDS = 0.2
TEXT_CHAT_INTERNAL_CANCEL_REASON = "text_chat_turn_complete"


def _pipecat_type_tag(type_: type) -> str:
    return f"{type_.__module__}.{type_.__name__}"


def _pipecat_json_serializer() -> JSONMessageSerializer:
    return JSONMessageSerializer()


def _serialize_text_chat_checkpoint_messages(messages: list[Any]) -> list[Any]:
    """Serialize Pipecat context messages for JSONB checkpoint storage."""
    # Pipecat's bus JSON serializer already knows how to preserve LLMContext,
    # LLMSpecificMessage, and binary provider fields such as Gemini signatures.
    # Keep the serializer shape dependency contained to these checkpoint helpers.
    encoded_context = _pipecat_json_serializer()._serialize_value(
        LLMContext(messages=list(messages))
    )
    encoded_data = (
        encoded_context.get("__data__") if isinstance(encoded_context, dict) else None
    )
    encoded_messages = (
        encoded_data.get("messages") if isinstance(encoded_data, dict) else None
    )
    if not isinstance(encoded_messages, list):
        raise TypeError("Pipecat LLMContext serializer returned an unexpected shape")
    for index, original in enumerate(messages):
        if isinstance(original, CallContextMessage):
            encoded_messages[index] = {"dograh_call_context_values": original.values}
    return encoded_messages


def _deserialize_text_chat_checkpoint_messages(messages: list[Any]) -> list[Any]:
    """Restore JSONB checkpoint messages to Pipecat context message objects."""
    restored_context = _pipecat_json_serializer()._deserialize_value(
        {
            "__type__": _pipecat_type_tag(LLMContext),
            "__data__": {"messages": list(messages)},
        }
    )
    if not isinstance(restored_context, LLMContext):
        raise TypeError("Pipecat LLMContext deserializer returned an unexpected type")
    return [
        CallContextMessage(message["dograh_call_context_values"])
        if isinstance(message, dict) and "dograh_call_context_values" in message
        else message
        for message in restored_context.get_messages()
    ]


def text_chat_trace_id(workflow_run_id: int) -> str:
    """Deterministic Langfuse trace id for a text-chat session.

    Each turn runs in its own short-lived pipeline, so there is no single
    long-running task to own the trace the way a voice call does. Deriving the
    id from the run id means every turn re-creates the *same* trace id and all
    per-turn spans land in one shared trace — without persisting extra state
    across the otherwise stateless turn requests.
    """
    digest = hashlib.sha256(f"dograh-text-chat:{workflow_run_id}".encode()).hexdigest()
    return digest[:32]


def default_text_chat_checkpoint() -> dict[str, Any]:
    return {
        "version": TEXT_CHAT_CHECKPOINT_VERSION,
        "anchor_turn_id": None,
        "current_node_id": None,
        "messages": [],
        "gathered_context": {},
        "tool_state": {},
    }


def normalize_text_chat_checkpoint(
    checkpoint: dict[str, Any] | None,
) -> dict[str, Any]:
    normalized = {
        **default_text_chat_checkpoint(),
        **(checkpoint or {}),
    }
    normalized["messages"] = list(normalized.get("messages") or [])
    normalized["gathered_context"] = dict(normalized.get("gathered_context") or {})
    normalized["tool_state"] = dict(normalized.get("tool_state") or {})
    return normalized


def unanswered_text_chat_user_message(
    session_data: dict[str, Any] | None,
) -> str | None:
    """The user text of a last turn that never completed when the session ended.

    ``append_text_chat_user_message`` persists the user's message into
    ``session_data`` and only folds it into ``checkpoint["messages"]`` once the
    turn completes. A session completed while a turn is in flight -- the worker
    died mid-turn, or an ``/end`` arrived carrying no ``expected_revision`` --
    or after its last turn failed therefore holds that message in its
    transcript but not in its checkpoint. Extraction reads it from here so it
    does not miss the last thing the user said, which is usually the one that
    matters most. Turns past a rewind cursor are not part of the conversation.
    """
    turns = visible_text_chat_turns(session_data or {})
    if not turns or turns[-1].get("status") not in ("pending", "failed"):
        return None
    user_message = turns[-1].get("user_message") or {}
    return ((user_message.get("text") or "").strip()) or None


def _visible_text_chat_checkpoint(
    session_data: dict[str, Any] | None,
    checkpoint: dict[str, Any] | None,
) -> dict[str, Any]:
    """The checkpoint of the conversation the session currently shows.

    A rewind moves ``cursor_turn_id`` back without touching the stored
    checkpoint, which still holds the turns after the cursor until the next
    message replaces them. The last visible completed turn's own checkpoint
    is the conversation as the user left it.
    """
    for turn in reversed(visible_text_chat_turns(session_data or {})):
        if turn.get("status") != "completed":
            continue
        if turn.get("checkpoint_after_turn"):
            return normalize_text_chat_checkpoint(turn["checkpoint_after_turn"])
        break
    return normalize_text_chat_checkpoint(checkpoint)


@dataclass
class TextChatTurnExecutionResult:
    assistant_text: str | None
    assistant_created_at: str
    events: list[dict[str, Any]]
    usage: dict[str, Any]
    checkpoint: dict[str, Any]
    gathered_context: dict[str, Any]
    initial_context: dict[str, Any]
    state: str
    is_completed: bool
    # The completion worker's handoff, set when this turn ended the chat.
    final_extraction_logs: dict[str, Any] = field(default_factory=dict)
    final_extraction: dict[str, Any] = field(default_factory=dict)


@dataclass
class TextChatFinalExtraction:
    """Handoff a completed chat leaves for the completion worker to extract."""

    logs: dict[str, Any]
    metadata: dict[str, Any]


@dataclass
class _ResponseWindowState:
    active_assistant_segments: int = 0
    active_llm_completions: int = 0
    pending_context_requests: int = 0
    blocking_tool_call_ids: set[str] = field(default_factory=set)
    terminal_tool_call_ids: set[str] = field(default_factory=set)
    outputs: list[str] = field(default_factory=list)

    def note_direct_context_request(self) -> None:
        self.pending_context_requests += 1

    def note_upstream_context_request(self) -> None:
        self.pending_context_requests += 1

    def note_llm_start(self) -> None:
        if self.pending_context_requests > 0:
            self.pending_context_requests -= 1
        self.active_llm_completions += 1

    def note_llm_end(self) -> None:
        if self.active_llm_completions > 0:
            self.active_llm_completions -= 1

    def note_assistant_turn_started(self) -> None:
        self.active_assistant_segments += 1

    def note_assistant_turn_stopped(self, content: str) -> None:
        if self.active_assistant_segments > 0:
            self.active_assistant_segments -= 1
        normalized_content = content.strip()
        if normalized_content:
            self.outputs.append(normalized_content)

    def note_function_call_in_progress(self, tool_call_id: str, blocking: bool) -> bool:
        if tool_call_id and tool_call_id in self.terminal_tool_call_ids:
            return False
        if blocking:
            self.blocking_tool_call_ids.add(tool_call_id)
        return True

    def note_function_call_result(
        self, tool_call_id: str, *, is_final: bool = True
    ) -> bool:
        if tool_call_id and tool_call_id in self.terminal_tool_call_ids:
            self.blocking_tool_call_ids.discard(tool_call_id)
            return False
        if is_final:
            self.blocking_tool_call_ids.discard(tool_call_id)
            if tool_call_id:
                self.terminal_tool_call_ids.add(tool_call_id)
        return True

    def note_function_call_cancel(self, tool_call_id: str) -> bool:
        self.blocking_tool_call_ids.discard(tool_call_id)
        if tool_call_id and tool_call_id in self.terminal_tool_call_ids:
            return False
        if tool_call_id:
            self.terminal_tool_call_ids.add(tool_call_id)
        return True

    @property
    def has_blocking_tool_calls(self) -> bool:
        return bool(self.blocking_tool_call_ids)

    @property
    def frontier_is_idle(self) -> bool:
        return (
            self.pending_context_requests == 0
            and self.active_llm_completions == 0
            and self.active_assistant_segments == 0
            and not self.has_blocking_tool_calls
        )


class _TaskQueueProxy:
    def __init__(self, queue_frame):
        self.queue_frame = queue_frame


class _TextChatCaptureProcessor(FrameProcessor):
    def __init__(
        self,
        response_window: _ResponseWindowState,
        context: LLMContext,
        engine: PipecatEngine,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__()
        self.last_activity_at = time.monotonic()
        self.activity_count = 0
        self.events: list[dict[str, Any]] = []
        self._on_event = on_event
        self._response_window = response_window
        self._context = context
        self._engine = engine

    def _touch(self) -> None:
        self.last_activity_at = time.monotonic()
        self.activity_count += 1

    def _append_event(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {
            "type": event_type,
            "created_at": datetime.now(UTC).isoformat(),
            "payload": jsonable_encoder(payload),
        }
        self.events.append(event)
        if self._on_event:
            self._on_event(event)

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        self._touch()
        playback = self._engine.speech_playback
        await playback.before_output(self, frame)
        if isinstance(
            frame, (SpeechBoundaryFrame, LLMFullResponseStartFrame, EndFrame)
        ):
            playback.after_output(self, frame)
        if isinstance(frame, (TextFrame, TTSSpeakFrame)) and frame.text.strip():
            playback.note_output()
        if isinstance(frame, TTSAudioRawFrame):
            playback.after_output(self, frame)

        if isinstance(frame, TTSSpeakFrame):
            append_to_context = (
                frame.append_to_context if frame.append_to_context is not None else True
            )
            text = frame.text.strip()
            if text:
                await self._engine.should_mute_user(BotStartedSpeakingFrame())
                self._response_window.outputs.append(text)
                self._append_event("bot_speech", {"text": text})
                if append_to_context:
                    self._context.add_message({"role": "assistant", "content": text})
                await self._engine.should_mute_user(BotStoppedSpeakingFrame())
            return

        if isinstance(frame, LLMContextFrame) and direction == FrameDirection.UPSTREAM:
            self._response_window.note_upstream_context_request()

        if isinstance(frame, TTSStartedFrame):
            await self._engine.should_mute_user(BotStartedSpeakingFrame())

        if isinstance(frame, TTSStoppedFrame):
            await self.push_frame(frame, direction)
            await self.push_frame(LLMAssistantPushAggregationFrame(), direction)
            await self._engine.should_mute_user(BotStoppedSpeakingFrame())
            return

        if (
            isinstance(frame, LLMFullResponseStartFrame)
            and direction == FrameDirection.DOWNSTREAM
        ):
            self._response_window.note_llm_start()
            # Text delivery is this pipeline's playback boundary. Feed the
            # shared engine tracker even though there is no audio transport.
            await self._engine.should_mute_user(BotStartedSpeakingFrame())

        if (
            isinstance(frame, LLMFullResponseEndFrame)
            and direction is FrameDirection.DOWNSTREAM
        ):
            self._response_window.note_llm_end()
            await self.push_frame(frame, direction)
            # Text chat has no TTS/output transport, so mixed text+tool responses
            # would otherwise leave function calls waiting forever on a
            # BotStoppedSpeakingFrame that never arrives.
            await self.push_frame(BotStoppedSpeakingFrame(), FrameDirection.UPSTREAM)
            await self._engine.should_mute_user(BotStoppedSpeakingFrame())
            playback.after_output(self, frame)
            return

        if isinstance(frame, FunctionCallInProgressFrame):
            if not self._response_window.note_function_call_in_progress(
                tool_call_id=frame.tool_call_id,
                blocking=frame.cancel_on_interruption,
            ):
                return
            self._append_event(
                "tool_call_started",
                {
                    "function_name": frame.function_name,
                    "tool_call_id": frame.tool_call_id,
                    "arguments": dict(frame.arguments or {}),
                    "group_id": frame.group_id,
                },
            )
        elif isinstance(frame, FunctionCallResultFrame):
            is_final = frame.properties is None or frame.properties.is_final
            if self._response_window.note_function_call_result(
                frame.tool_call_id, is_final=is_final
            ):
                self._append_event(
                    "tool_call_result",
                    {
                        "function_name": frame.function_name,
                        "tool_call_id": frame.tool_call_id,
                        "result": frame.result,
                    },
                )
        elif isinstance(frame, FunctionCallCancelFrame):
            if self._response_window.note_function_call_cancel(frame.tool_call_id):
                self._append_event(
                    "tool_call_cancelled",
                    {
                        "function_name": frame.function_name,
                        "tool_call_id": frame.tool_call_id,
                    },
                )
        elif isinstance(frame, EndFrame):
            self._append_event("session_end", {"reason": frame.reason})
        elif isinstance(frame, CancelFrame):
            if frame.reason != TEXT_CHAT_INTERNAL_CANCEL_REASON:
                self._append_event("session_cancelled", {"reason": frame.reason})

        await self.push_frame(frame, direction)


def _merge_usage_info(
    existing: dict[str, Any] | None,
    delta: dict[str, Any] | None,
) -> dict[str, Any]:
    merged = dict(existing or {})
    delta = dict(delta or {})

    merged_llm = dict(merged.get("llm") or {})
    for key, value in (delta.get("llm") or {}).items():
        current = dict(merged_llm.get(key) or {})
        merged_llm[key] = {
            "prompt_tokens": int(current.get("prompt_tokens") or 0)
            + int(value.get("prompt_tokens") or 0),
            "completion_tokens": int(current.get("completion_tokens") or 0)
            + int(value.get("completion_tokens") or 0),
            "total_tokens": int(current.get("total_tokens") or 0)
            + int(value.get("total_tokens") or 0),
            "cache_read_input_tokens": int(current.get("cache_read_input_tokens") or 0)
            + int(value.get("cache_read_input_tokens") or 0),
            "cache_creation_input_tokens": int(
                current.get("cache_creation_input_tokens") or 0
            )
            + int(value.get("cache_creation_input_tokens") or 0),
        }
    merged["llm"] = merged_llm

    if "prompt_cache" in merged or "prompt_cache" in delta:
        merged["prompt_cache"] = list(merged.get("prompt_cache") or []) + list(
            delta.get("prompt_cache") or []
        )

    for section in ("tts", "stt"):
        merged_section = dict(merged.get(section) or {})
        for key, value in (delta.get(section) or {}).items():
            merged_section[key] = float(merged_section.get(key) or 0) + float(value)
        merged[section] = merged_section

    merged["call_duration_seconds"] = int(
        merged.get("call_duration_seconds") or 0
    ) + int(delta.get("call_duration_seconds") or 0)

    return merged


def merge_text_chat_usage_info(
    existing: dict[str, Any] | None,
    delta: dict[str, Any] | None,
) -> dict[str, Any]:
    return _merge_usage_info(existing, delta)


def _resolve_checkpoint_for_pending_turn(
    session_data: dict[str, Any],
    checkpoint: dict[str, Any] | None,
) -> dict[str, Any]:
    turns = list(session_data.get("turns") or [])
    if not turns:
        return normalize_text_chat_checkpoint(checkpoint)

    pending_turn = turns[-1]
    if pending_turn.get("status") != "pending":
        return normalize_text_chat_checkpoint(checkpoint)

    for turn in reversed(turns[:-1]):
        if turn.get("status") != "completed":
            continue
        stored_checkpoint = turn.get("checkpoint_after_turn")
        if stored_checkpoint:
            return normalize_text_chat_checkpoint(stored_checkpoint)
        break

    return normalize_text_chat_checkpoint(checkpoint)


async def _wait_for_quiescence(
    *,
    capture_processor: _TextChatCaptureProcessor,
    response_window: _ResponseWindowState,
    runner_task: asyncio.Task,
    activity_marker: int,
    timeout_seconds: float = TEXT_CHAT_TURN_TIMEOUT_SECONDS,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds

    while loop.time() < deadline:
        if runner_task.done():
            await runner_task
            return

        if (
            capture_processor.activity_count <= activity_marker
            and response_window.frontier_is_idle
        ):
            await asyncio.sleep(0.05)
            continue

        if (
            response_window.frontier_is_idle
            and (time.monotonic() - capture_processor.last_activity_at)
            >= TEXT_CHAT_IDLE_SETTLE_SECONDS
        ):
            return

        await asyncio.sleep(0.05)

    raise TimeoutError(
        "Timed out waiting for text chat response window to settle "
        f"(pending_context_requests={response_window.pending_context_requests}, "
        f"active_llm_completions={response_window.active_llm_completions}, "
        f"active_assistant_segments={response_window.active_assistant_segments}, "
        f"blocking_tool_calls={sorted(response_window.blocking_tool_call_ids)})"
    )


async def execute_text_chat_pending_turn(
    *,
    workflow_run_id: int,
    workflow_id: int,
    session_data: dict[str, Any],
    checkpoint: dict[str, Any] | None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> TextChatTurnExecutionResult:
    turns = list(session_data.get("turns") or [])
    if not turns or turns[-1].get("status") != "pending":
        raise ValueError("Text chat session has no pending turn to execute")

    pending_turn = turns[-1]
    pending_user_message = (
        ((pending_turn.get("user_message") or {}).get("text") or "").strip()
        if pending_turn.get("user_message") is not None
        else None
    )
    workflow_run, _ = await db_client.get_workflow_run_with_context(workflow_run_id)
    if not workflow_run or workflow_run.workflow_id != workflow_id:
        raise ValueError("Workflow run not found for text chat execution")
    if workflow_run.definition is None:
        raise ValueError("Workflow run is missing a pinned definition")
    if workflow_run.workflow is None or workflow_run.workflow.user is None:
        raise ValueError("Workflow run is missing workflow context")

    workflow = await db_client.get_workflow(
        workflow_id, organization_id=workflow_run.workflow.organization_id
    )
    if workflow is None:
        raise ValueError("Workflow not found for text chat execution")
    # Stamp the async context so OTEL spans are tagged with this org and routed
    # to its Langfuse project (the voice paths do this in run_pipeline /
    # webrtc_signaling; the text path previously skipped it, so its spans never
    # reached org-specific exporters).
    set_current_org_id(workflow.organization_id)

    run_definition = workflow_run.definition
    run_configs = run_definition.workflow_configurations or {}

    from api.services.configuration.run_model_configuration import (
        get_effective_ai_model_configuration_for_run,
    )

    user_config = await get_effective_ai_model_configuration_for_run(
        organization_id=workflow.organization_id,
        workflow_configurations=run_configs,
        workflow_run=workflow_run,
    )
    if user_config.llm is None:
        raise ValueError("Text chat requires an LLM configuration")

    workflow_graph = WorkflowGraph(
        ReactFlowDTO.model_validate(run_definition.workflow_json),
        skip_instance_constraints_for={"trigger"},
    )

    from api.services.managed_model_services import (
        MPS_CORRELATION_ID_CONTEXT_KEY,
        ensure_mps_correlation_id,
    )

    base_initial_context = dict(workflow_run.initial_context or {})
    mps_correlation_id = await ensure_mps_correlation_id(
        ai_model_config=user_config,
        workflow_run_id=workflow_run_id,
        initial_context=base_initial_context,
    )

    initial_context = {
        **base_initial_context,
        "workflow_run_id": workflow_run_id,
    }
    if mps_correlation_id:
        initial_context[MPS_CORRELATION_ID_CONTEXT_KEY] = mps_correlation_id

    base_checkpoint = _resolve_checkpoint_for_pending_turn(session_data, checkpoint)

    # Text sessions create a fresh pipeline for every turn. Run the Start-node
    # pre-call fetch only before the first node opening, then persist the
    # hydrated context and any patched model setup so later per-turn pipelines
    # reuse them without fetching again. This must happen before
    # PipecatEngine.set_node(), which renders the Start-node prompt and
    # greeting from call_context_vars, and before this turn's LLM is created.
    is_initial_node_opening = base_checkpoint.get(
        "current_node_id"
    ) is None and not any(turn.get("status") == "completed" for turn in turns[:-1])
    start_node = workflow_graph.nodes.get(workflow_graph.start_node_id)
    if (
        is_initial_node_opening
        and start_node
        and start_node.should_run_pre_call_fetch(None)
        and start_node.pre_call_fetch_url
    ):
        fetched = await execute_pre_call_fetch_result(
            url=start_node.pre_call_fetch_url,
            method=start_node.pre_call_fetch_method,
            custom_headers=start_node.pre_call_fetch_headers,
            body_template=start_node.pre_call_fetch_body,
            credential_uuid=start_node.pre_call_fetch_credential_uuid,
            call_context_vars=initial_context,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            organization_id=workflow.organization_id,
        )
        if fetched.initial_context:
            initial_context = merge_external_initial_context(
                initial_context, fetched.initial_context
            )
        if fetched.model_overrides is not None:
            user_config = (
                await apply_pre_call_model_overrides(
                    organization_id=workflow.organization_id,
                    workflow_run=workflow_run,
                    run_model_configuration=user_config,
                    fetched=fetched,
                )
                or user_config
            )

    llm = create_llm_service(
        user_config, correlation_id=mps_correlation_id, spoken_output=False
    )
    inference_llm = llm
    call_dispositions = WorkflowConfigurationDefaults.model_validate(
        {"call_dispositions": run_configs.get("call_dispositions") or []}
    ).call_dispositions
    # Transitions extract inside the turn. Final extraction and the disposition
    # are deferred to the completion worker, which builds its own client.
    variable_extraction_llm = (
        create_llm_service(
            user_config,
            correlation_id=mps_correlation_id,
            usage_context="variable_extraction",
        )
        if workflow_graph.uses_variable_extraction()
        and user_config.llm.provider == ServiceProviders.DOGRAH.value
        else llm
    )

    initial_context["runtime_configuration"] = get_llm_runtime_configuration(
        user_config
    )

    await db_client.update_workflow_run(
        workflow_run_id,
        initial_context=initial_context,
    )

    context = LLMContext()
    context.set_messages(
        _deserialize_text_chat_checkpoint_messages(base_checkpoint["messages"])
    )
    response_window = _ResponseWindowState()

    async def send_node_transition(
        node_id: str,
        node_name: str,
        previous_node_id: str | None,
        previous_node_name: str | None,
        allow_interrupt: bool = False,
    ) -> None:
        capture_processor._append_event(
            "node_transition",
            {
                "node_id": node_id,
                "node_name": node_name,
                "previous_node_id": previous_node_id,
                "previous_node_name": previous_node_name,
                "allow_interrupt": allow_interrupt,
            },
        )

    embeddings_api_key = None
    embeddings_model = None
    embeddings_base_url = None
    embeddings_provider = None
    embeddings_endpoint = None
    embeddings_api_version = None
    if user_config.embeddings:
        from api.services.configuration.ai_model_configuration import (
            apply_managed_embeddings_base_url,
        )

        embeddings_api_key = user_config.embeddings.api_key
        embeddings_model = user_config.embeddings.model
        embeddings_provider = getattr(user_config.embeddings, "provider", None)
        embeddings_base_url = apply_managed_embeddings_base_url(
            provider=embeddings_provider,
            base_url=getattr(user_config.embeddings, "base_url", None),
        )
        embeddings_endpoint = getattr(user_config.embeddings, "endpoint", None)
        embeddings_api_version = getattr(user_config.embeddings, "api_version", None)

    has_recordings = await db_client.has_active_recordings(workflow.organization_id)
    context_compaction_enabled = (workflow.workflow_configurations or {}).get(
        "context_compaction_enabled", False
    )
    engine = PipecatEngine(
        llm=llm,
        inference_llm=inference_llm,
        variable_extraction_llm=variable_extraction_llm,
        context=context,
        workflow=workflow_graph,
        call_context_vars=initial_context,
        workflow_run_id=workflow_run_id,
        node_transition_callback=send_node_transition,
        embeddings_api_key=embeddings_api_key,
        embeddings_model=embeddings_model,
        embeddings_base_url=embeddings_base_url,
        embeddings_provider=embeddings_provider,
        embeddings_endpoint=embeddings_endpoint,
        embeddings_api_version=embeddings_api_version,
        has_recordings=has_recordings,
        context_compaction_enabled=context_compaction_enabled,
        prompt_variables=PromptVariablesConfiguration.model_validate(
            run_configs.get("prompt_variables") or {}
        ),
        call_dispositions=call_dispositions,
        # Each text turn owns a short-lived pipeline. Complete extraction before
        # leaving a node so teardown cannot discard the result before checkpointing.
        run_transition_variable_extraction_in_background=False,
        # The turn tears its pipeline down -- and with it the LLM client --
        # as soon as the reply settles, so the end of the chat only freezes
        # its extraction for the completion worker.
        defer_final_extraction=True,
    )
    engine.active_agent.workflow_id = workflow.id
    engine.active_agent.definition_id = run_definition.id
    engine.active_agent.model_configuration_snapshot = dict(
        workflow_run.model_configuration_snapshot or {}
    )
    engine._gathered_context = dict(base_checkpoint["gathered_context"])
    capture_processor = _TextChatCaptureProcessor(
        response_window, context, engine, on_event=on_event
    )

    assistant_params = LLMAssistantAggregatorParams()
    context_aggregator = LLMContextAggregatorPair(
        context, assistant_params=assistant_params
    )
    assistant_context_aggregator = context_aggregator.assistant()

    @assistant_context_aggregator.event_handler("on_assistant_turn_started")
    async def on_assistant_turn_started(_aggregator):
        response_window.note_assistant_turn_started()

    @assistant_context_aggregator.event_handler("on_assistant_turn_stopped")
    async def on_assistant_turn_stopped(_aggregator, message):
        response_window.note_assistant_turn_stopped(message.content or "")
        if text := (message.content or "").strip():
            capture_processor._append_event("bot_speech", {"text": text})

    # Text chat has no wire transport; reuse the neutral 16 kHz config shape
    # from the browser pipeline so TTS/recording helpers still have sane defaults.
    audio_config = create_audio_config(WorkflowRunMode.SMALLWEBRTC.value)
    pipeline_metrics_aggregator = PipelineMetricsAggregator()

    # Stitch every per-turn pipeline of this session into one Langfuse trace by
    # handing each task the same remote parent context (derived from the run id).
    trace_id = text_chat_trace_id(workflow_run_id)
    conversation_parent_context = build_remote_parent_context(trace_id)
    # The stitched trace has no real root span (each per-turn conversation span
    # hangs off a synthetic remote parent), so Langfuse can't infer a name and
    # shows "Unnamed trace". Name it explicitly via the conversation span.
    trace_span_attributes = {
        "langfuse.trace.name": workflow_run.name or f"text-chat-{workflow_run_id}"
    }
    pipeline = Pipeline(
        [
            llm,
            capture_processor,
            assistant_context_aggregator,
            pipeline_metrics_aggregator,
        ]
    )
    task = create_pipeline_task(
        pipeline,
        workflow_run_id,
        audio_config,
        conversation_parent_context=conversation_parent_context,
        conversation_type="text",
        additional_span_attributes=trace_span_attributes,
    )

    @task.event_handler("on_pipeline_error")
    async def on_pipeline_error(_task, frame):
        # Voice calls classify errors in RealtimeFeedbackObserver, which text
        # chat does not attach. Without this, a provider rejecting the
        # customer's own key shows up only as the worker's untagged
        # "can no longer do its job".
        if isinstance(frame, ErrorFrame):
            log_failure(classify_error_frame(frame), fatal=is_terminal_error(frame))

    runner_task = asyncio.create_task(run_pipeline_worker(task))

    engine.call_worker = task
    engine.set_audio_config(audio_config)
    engine.set_transport_output(_TaskQueueProxy(task.queue_frame))
    engine.set_fetch_recording_audio(
        create_recording_audio_fetcher(
            organization_id=workflow.organization_id,
            pipeline_sample_rate=audio_config.pipeline_sample_rate,
        )
    )

    try:
        await wait_for_pipeline_worker_started(task, timeout=5.0, run_task=runner_task)

        await engine.initialize()

        current_node_id = base_checkpoint.get("current_node_id")
        target_node_id = current_node_id or workflow_graph.start_node_id
        await engine.set_node(
            target_node_id,
            emit_transition_event=current_node_id is None,
        )
        engine.call_monitor.activate()

        opening_marker = capture_processor.activity_count
        opening_expects_llm = pending_user_message is None and (
            current_node_id == target_node_id
            or await asyncio.to_thread(engine.get_node_greeting, target_node_id) is None
        )
        if opening_expects_llm:
            response_window.note_direct_context_request()
        opening = await engine.queue_node_opening(
            node_id=target_node_id,
            previous_node_id=current_node_id,
            generate_if_no_greeting=pending_user_message is None,
        )
        if opening.action != "llm" and opening_expects_llm:
            response_window.pending_context_requests = max(
                0, response_window.pending_context_requests - 1
            )
        if opening.action != "none":
            await _wait_for_quiescence(
                capture_processor=capture_processor,
                response_window=response_window,
                runner_task=runner_task,
                activity_marker=opening_marker,
            )

        if pending_user_message is not None:
            context.add_message({"role": "user", "content": pending_user_message})
            generation_marker = capture_processor.activity_count
            response_window.note_direct_context_request()
            engine.expect_response()
            await llm.queue_frame(LLMContextFrame(context))
            await _wait_for_quiescence(
                capture_processor=capture_processor,
                response_window=response_window,
                runner_task=runner_task,
                activity_marker=generation_marker,
            )

        if engine.is_call_disposed():
            # Disposal stamps the call status and disposition and freezes the
            # final extraction, and the conversation span it nests that
            # extraction under is gone once the pipeline is cancelled below. A
            # turn that completed the chat without them would lose all three,
            # so past the turn's budget it fails instead, like a reply that
            # never settles, and the chat stays open for `/end` or the
            # inactivity sweeper to complete.
            try:
                async with asyncio.timeout(TEXT_CHAT_TURN_TIMEOUT_SECONDS):
                    await engine.wait_for_call_shutdown()
            except TimeoutError:
                raise TimeoutError(
                    "Timed out waiting for the text chat to finish ending"
                ) from None
    finally:
        try:
            if not task.has_finished():
                await task.cancel(reason=TEXT_CHAT_INTERNAL_CANCEL_REASON)
            await runner_task
        finally:
            await engine.close_mcp_sessions()
            await engine.cleanup()

    gathered_context = await engine.get_gathered_context()
    assistant_text = (
        "\n\n".join(part for part in response_window.outputs if part).strip()
        if response_window.outputs
        else None
    )
    assistant_created_at = datetime.now(UTC).isoformat()
    usage = pipeline_metrics_aggregator.get_all_usage_metrics_serialized()
    current_node = engine.active_agent.current_node
    context_messages = context.get_messages()
    encoded_messages = _serialize_text_chat_checkpoint_messages(context_messages)
    encoded_gathered_context = jsonable_encoder(gathered_context)
    encoded_tool_state = jsonable_encoder(base_checkpoint.get("tool_state") or {})

    updated_checkpoint = {
        "version": TEXT_CHAT_CHECKPOINT_VERSION,
        "anchor_turn_id": pending_turn.get("id"),
        "current_node_id": current_node.id if current_node else None,
        "messages": encoded_messages,
        "gathered_context": encoded_gathered_context,
        "tool_state": encoded_tool_state,
    }

    trace_url = get_trace_url(trace_id, org_id=workflow.organization_id)
    if trace_url:
        encoded_gathered_context = {**encoded_gathered_context, "trace_url": trace_url}

    encoded_events = jsonable_encoder(capture_processor.events)
    encoded_usage = jsonable_encoder(usage)
    encoded_initial_context = jsonable_encoder(initial_context)

    return TextChatTurnExecutionResult(
        assistant_text=assistant_text,
        assistant_created_at=assistant_created_at,
        events=encoded_events,
        usage=encoded_usage,
        checkpoint=updated_checkpoint,
        gathered_context=encoded_gathered_context,
        initial_context=encoded_initial_context,
        state=(
            WorkflowRunState.COMPLETED.value
            if engine.is_call_disposed()
            else WorkflowRunState.RUNNING.value
        ),
        is_completed=engine.is_call_disposed(),
        final_extraction_logs=jsonable_encoder(engine.final_extraction_logs()),
        final_extraction=engine.final_extraction_metadata(),
    )


async def freeze_text_chat_final_extraction(
    *,
    workflow_run_id: int,
    workflow_id: int,
    organization_id: int,
    checkpoint: dict[str, Any] | None,
    completion_reason: str,
    session_data: dict[str, Any] | None = None,
) -> TextChatFinalExtraction | None:
    """Freeze the final extraction of a chat that ends outside any turn.

    A chat the user closes, or the inactivity sweeper ends, never reaches an
    end node, so no turn's engine disposes of it. This freezes the current
    node's variables and the disposition, with ``completion_reason`` as its
    fallback, for the completion worker to extract -- as a turn that ends the
    chat does.

    Returns None when there is nothing to extract. Never raises: the caller
    persists completion *after* this, so an escaping exception would leave the
    chat incomplete -- no transcript, no completion job and no webhook at all.
    Parsing the stored checkpoint is therefore inside the handler too: a legacy
    or corrupt shape raises from `normalize_text_chat_checkpoint` and
    `_deserialize_text_chat_checkpoint_messages` (which rejects unexpected
    shapes by design), not just from the work below.
    """
    try:
        base_checkpoint = _visible_text_chat_checkpoint(session_data, checkpoint)
        current_node_id = base_checkpoint.get("current_node_id")
        if not current_node_id:
            # No turn ever completed, so no node was entered and nothing was said.
            return None

        messages = _deserialize_text_chat_checkpoint_messages(
            base_checkpoint["messages"]
        )
        # The checkpoint lags a last turn that never completed; its user message
        # lives in session_data. The transcript already includes it, so
        # extraction must too or the two disagree about what was said.
        unanswered_message = unanswered_text_chat_user_message(session_data)
        if unanswered_message:
            messages = [*messages, {"role": "user", "content": unanswered_message}]

        if not any(
            isinstance(message, dict) and message.get("role") == "user"
            for message in messages
        ):
            # Only the greeting happened. Nothing to extract or classify.
            return None

        # `get_workflow_run_with_context` is the unscoped system-caller read, so
        # the run is fetched by id and its ownership validated here instead --
        # the workflow_id check alone proves nothing, being derived from this
        # same row. See api/AGENTS.md, "Organization Scoping (Security)".
        (
            workflow_run,
            run_organization_id,
        ) = await db_client.get_workflow_run_with_context(workflow_run_id)
        if (
            not workflow_run
            or workflow_run.workflow_id != workflow_id
            or workflow_run.definition is None
            or workflow_run.workflow is None
        ):
            return None
        if run_organization_id != organization_id:
            # A caller reached a run outside the organization it authorized
            # against. Nothing is frozen, and it is logged rather than silently
            # skipped because it means a bug upstream, not an ordinary
            # "nothing to extract".
            logger.warning(
                f"Refusing final text-chat extraction for run {workflow_run_id}: "
                f"run belongs to organization {run_organization_id}, "
                f"caller authorized against {organization_id}"
            )
            return None

        run_definition = workflow_run.definition
        workflow_graph = WorkflowGraph(
            ReactFlowDTO.model_validate(run_definition.workflow_json),
            skip_instance_constraints_for={"trigger"},
        )
        run_configs = run_definition.workflow_configurations or {}
        call_dispositions = WorkflowConfigurationDefaults.model_validate(
            {"call_dispositions": run_configs.get("call_dispositions") or []}
        ).call_dispositions

        context = LLMContext()
        context.set_messages(messages)
        engine = PipecatEngine(
            context=context,
            workflow=workflow_graph,
            call_context_vars=dict(workflow_run.initial_context or {}),
            workflow_run_id=workflow_run_id,
            call_dispositions=call_dispositions,
            defer_final_extraction=True,
        )
        engine.active_agent.workflow_id = workflow_run.workflow_id
        engine.active_agent.definition_id = run_definition.id
        engine.active_agent.model_configuration_snapshot = dict(
            workflow_run.model_configuration_snapshot or {}
        )
        await engine.freeze_final_extraction_standalone(
            workflow_graph.nodes.get(current_node_id),
            call_status=completion_reason,
            disposition_mapping=await get_disposition_mapping(organization_id),
        )
        return TextChatFinalExtraction(
            logs=jsonable_encoder(engine.final_extraction_logs()),
            metadata=engine.final_extraction_metadata(),
        )
    except Exception as e:
        # Extraction is best-effort: never block a chat from completing.
        logger.error(
            f"Freezing final text-chat extraction failed for run {workflow_run_id}: {e}"
        )
        return None
