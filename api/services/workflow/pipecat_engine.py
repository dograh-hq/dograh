from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import (
    TYPE_CHECKING,
    Literal,
    Optional,
    Union,
)

from opentelemetry import trace as otel_trace
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    FunctionCallResultProperties,
    SpeechBoundaryFrame,
)
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.settings import LLMSettings
from pipecat.utils.enums import EndTaskReason

from api.db import db_client
from api.enums import ToolCategory
from api.errors.failure import (
    classify_exception,
    failure_metadata_for_processor,
    log_failure,
)
from api.schemas.workflow_configurations import (
    CallDispositionOption,
    PromptVariablesConfiguration,
)
from api.services.pipecat.audio_playback import play_audio
from api.services.pipecat.call_monitor_processor import CallMonitorProcessor
from api.services.pipecat.call_opening import CallOpening
from api.services.pipecat.greeting import GreetingController
from api.services.pipecat.speech_playback import (
    PlaybackOutcome,
    SpeechPlayback,
    SpeechPlaybackTracker,
)
from api.services.workflow.agent_runtime import AgentRuntime, new_visit_id
from api.services.workflow.workflow_graph import Node, WorkflowGraph

if TYPE_CHECKING:
    from pipecat.frames.frames import Frame
    from pipecat.services.anthropic.llm import AnthropicLLMService
    from pipecat.services.google.llm import GoogleLLMService
    from pipecat.services.openai.llm import OpenAILLMService
    from pipecat.utils.tracing.tracing_context import TracingContext

    from api.schemas.ai_model_configuration import EffectiveAIModelConfiguration

    LLMService = Union[OpenAILLMService, AnthropicLLMService, GoogleLLMService]

import asyncio
import time
from functools import partial

from loguru import logger

from api.services.managed_model_services import MPS_CORRELATION_ID_CONTEXT_KEY
from api.services.workflow import pipecat_engine_callbacks as engine_callbacks
from api.services.workflow.answer_handling import ANSWER_TERMINAL_REASONS, handle_answer
from api.services.workflow.conversation_history import (
    build_conversation_history,
    normalize_conversation,
)
from api.services.workflow.disposition_extraction import (
    CALL_DISPOSITION_CONTEXT_KEY,
    DispositionExtractionService,
)
from api.services.workflow.disposition_mapping import (
    apply_disposition_mapping,
    get_disposition_mapping,
)
from api.services.workflow.initial_context import GREETING_OVERRIDE_CONTEXT_KEY
from api.services.workflow.mcp_tool_session import McpToolSession
from api.services.workflow.pipecat_engine_context_composer import (
    compose_functions_for_node,
    compose_system_prompt_for_node,
)
from api.services.workflow.pipecat_engine_context_summarizer import (
    ContextSummarizationManager,
)
from api.services.workflow.pipecat_engine_custom_tools import (
    CustomToolManager,
)
from api.services.workflow.pipecat_engine_variable_extractor import (
    ENGINE_OWNED_CONTEXT_KEYS,
    VariableExtractionManager,
    extraction_prompt_is_static,
)
from api.services.workflow.prompt_variables import (
    call_variable_context,
    node_has_jinja_prompt,
    prompt_templates,
    resolve_call_variables,
    update_call_context,
)
from api.services.workflow.tools.knowledge_base import (
    retrieve_from_knowledge_base,
)
from api.utils.template_renderer import render_template

CALL_STATUS_CONTEXT_KEY = "call_status"

# How long the terminal extraction gets before the call is disposed of without
# it. In-pipeline cancellations funnel through `end_call_with_reason`, so this
# coroutine is now the only thing that ends the pipeline: an LLM that never
# answers would otherwise hold the call, its telephony channel and every
# service behind it open indefinitely. Measured on the abrupt-hangup path at
# p50 1.4s / p90 4.0s / max 21.3s, so this cuts off the tail and nothing else.
FINAL_EXTRACTION_TIMEOUT_SECONDS = 10.0
PROMPT_EXTRACTION_WAIT_SECONDS = 2.0
INITIAL_AGENT_STARTUP_TIMEOUT_SECONDS = 20.0


@dataclass(frozen=True)
class NodeOpeningResult:
    """The opening action and the playback owned by that invocation."""

    action: Literal["none", "greeting", "llm"]
    playback: SpeechPlayback | None = None


class PipecatEngine:
    def __init__(
        self,
        *,
        task: PipelineWorker | None = None,
        llm: Optional["LLMService"] = None,
        inference_llm: Optional["LLMService"] = None,
        variable_extraction_llm: Optional["LLMService"] = None,
        context: LLMContext | None = None,
        workflow: WorkflowGraph,
        call_context_vars: dict,
        workflow_run_id: int | None = None,
        on_agent_configured: Callable[["EffectiveAIModelConfiguration"], None]
        | None = None,
        node_transition_callback: Callable[
            [str, str, str | None, str | None, bool], Awaitable[None]
        ]
        | None = None,
        embeddings_api_key: str | None = None,
        embeddings_model: str | None = None,
        embeddings_base_url: str | None = None,
        embeddings_provider: str | None = None,
        embeddings_endpoint: str | None = None,
        embeddings_api_version: str | None = None,
        has_recordings: bool = False,
        is_realtime: bool = False,
        context_compaction_enabled: bool = False,
        run_transition_variable_extraction_in_background: bool = True,
        call_dispositions: Sequence[CallDispositionOption] | None = None,
        defer_final_extraction: bool = False,
        prompt_variables: PromptVariablesConfiguration | None = None,
    ):
        self._on_agent_configured = on_agent_configured
        self._call_worker = task
        self._is_realtime = is_realtime
        # LLM used for out-of-band inference (variable extraction, context
        # summarization). Falls back to the pipeline LLM when not provided.
        # In realtime mode the pipeline LLM is a speech-to-speech service
        # that does not implement run_inference, so a separate text LLM
        # must be passed in.
        resolved_inference_llm = inference_llm or llm
        # Execution state belongs to a visit; call resources stay on the engine.
        self._active_agent: AgentRuntime = AgentRuntime(
            visit_id=new_visit_id(),
            workflow_id=0,
            definition_id=None,
            workflow_name="",
            workflow=workflow,
            llm=llm,
            inference_llm=resolved_inference_llm,
            # Variable and disposition extraction can share a separately
            # tagged managed-model client without rerouting normal
            # conversation calls.
            variable_extraction_llm=variable_extraction_llm or resolved_inference_llm,
            worker=task,
            is_realtime=is_realtime,
            entered_at=time.time(),
            prompt_variables=(
                PromptVariablesConfiguration()
                if is_realtime
                else prompt_variables or PromptVariablesConfiguration()
            ),
        )
        self._active_agent.greeting_override = (call_context_vars or {}).get(
            GREETING_OVERRIDE_CONTEXT_KEY
        )
        self._agent_on_hold = False
        self._pending_agent: AgentRuntime | None = None
        self._retired_agents: list[AgentRuntime] = []
        self._agent_visits: list[dict] = []
        self._transfer_outcomes: list[dict] = []
        # Set by run setup on every cascade call; a realtime call gets none
        # and so can never transfer.
        self._agent_factory = None
        self._transfer_coordinator = None
        self.context = context
        self._call_context_vars = call_context_vars
        self._workflow_run_id = workflow_run_id
        self._node_transition_callback = node_transition_callback
        self._run_transition_variable_extraction_in_background = (
            run_transition_variable_extraction_in_background
        )
        self._call_dispositions = tuple(call_dispositions or ())
        self._initialized = False
        self._call_disposed = False
        self._shutdown_task: asyncio.Task | None = None
        self._initial_agent_startup: asyncio.Task[bool] | None = None
        self._gathered_context: dict = {}
        self._response_timeout_task: asyncio.Task | None = None
        self._pending_farewell_task: asyncio.Task | None = None
        self._pending_extraction_tasks: set[asyncio.Task] = set()
        self._prompt_prewarm_tasks: set[asyncio.Task] = set()
        self._pending_extraction_requests: dict[asyncio.Task, dict] = {}
        self._defer_final_extraction = defer_final_extraction
        self._final_extraction_snapshot: dict | None = None
        self._final_extraction_metadata: dict = {}
        # True once terminal call disposal has run its synchronous extraction.
        # Recoverable operations such as a failed transfer use a repeatable
        # flush and must not consume this one-shot finalization state.
        self._final_extraction_done: bool = False

        # Will be set later in initialize() when we have
        # access to _context
        self._variable_extraction_manager = None
        self._disposition_extraction_service: DispositionExtractionService | None = None

        # Track current LLM reference text for TTS aggregation correction
        self._current_llm_generation_reference_text: str = ""

        # Controls whether user input should be muted
        self._mute_pipeline: bool = False
        self.answer_supervisor = None
        self._answer_user_aggregator = None

        self.speech_playback = SpeechPlaybackTracker()
        self.opening = CallOpening()
        self.call_monitor = CallMonitorProcessor(
            response_source=lambda: (
                None if self.transfer_in_progress else self.active_agent.llm
            ),
            on_response_timeout=self._on_response_timeout,
            on_user_idle=self._on_user_idle,
            conversation_enabled=self._conversation_enabled,
            greeting_finished=lambda: (
                self.speech_playback.greeting is not None
                and self.speech_playback.greeting.outcome
                in (PlaybackOutcome.PLAYED, PlaybackOutcome.INTERRUPTED)
            ),
            max_duration_end_task_callback=self.create_max_duration_callback(),
        )
        self.speech_playback.add_observer(self.call_monitor)
        self.greeting = GreetingController(
            self.speech_playback,
            lambda: self.context,
            is_screening=lambda: (
                self.answer_supervisor is not None
                and self.answer_supervisor.awaiting_screening_pickup
            ),
        )

        # Tracks whether the bot is currently speaking (for allow_interrupt logic)
        self._bot_is_speaking: bool = False

        # Custom tool manager (initialized in initialize())
        self._custom_tool_manager: CustomToolManager | None = None

        # Cached organization ID (resolved lazily from workflow run)
        self._organization_id: int | None = None

        # The organization's disposition mapping, loaded once in initialize().
        # Held on the engine rather than fetched where it is used because the
        # two places that stamp a disposition -- set_call_disposition and
        # end_call_with_reason -- run on the teardown path, where a DB round
        # trip cannot be afforded (see end_call_with_reason). Empty means
        # "no mapping", which is the identity translation.
        self._disposition_mapping: dict[str, str] = {}

        # Embeddings configuration (passed from run_pipeline.py)
        self._embeddings_api_key: str | None = embeddings_api_key
        self._embeddings_model: str | None = embeddings_model
        self._embeddings_base_url: str | None = embeddings_base_url
        self._embeddings_provider: str | None = embeddings_provider
        self._embeddings_endpoint: str | None = embeddings_endpoint
        self._embeddings_api_version: str | None = embeddings_api_version

        # Audio configuration (set via set_audio_config from _run_pipeline)
        self._audio_config = None

        # Transport output processor for injecting audio directly into the
        # output, bypassing STT (set via set_transport_output from _run_pipeline)
        self._transport_output = None

        # Recording audio fetcher (set via set_fetch_recording_audio from _run_pipeline)
        self._fetch_recording_audio = None

        # Organization-level availability; each formatted node prompt decides
        # whether to enable recording response instructions and routing.
        self._has_recordings: bool = has_recordings

        # Background context summarization on node transitions
        self._context_compaction_enabled: bool = context_compaction_enabled
        self._context_summarization_manager: ContextSummarizationManager | None = None

    @property
    def active_agent(self) -> AgentRuntime:
        """The agent currently entitled to speak to the caller."""
        return self._active_agent

    @property
    def pending_agent(self) -> AgentRuntime | None:
        """An agent prepared for a handoff that has not committed yet."""
        return self.__dict__.get("_pending_agent")

    @property
    def call_worker(self) -> PipelineWorker | None:
        """The worker that lives for the whole call.

        Transport, recording, recognition, the shared aggregators and the call
        timer run here. An agent's generation stage may run in a worker of its
        own; this one outlives all of them. Not called "the task": with agent
        workers in play that name says nothing about which worker is meant,
        and ending the call, resolving the call trace and speaking a line each
        belong to a different one.
        """
        return self.__dict__.get("_call_worker")

    @call_worker.setter
    def call_worker(self, worker: PipelineWorker | None) -> None:
        """Bind the call-scoped worker, which is built after the engine.

        A realtime call's only agent runs in this same worker, so binding the
        call worker also completes that agent. A cascade agent has a worker of
        its own and is left alone here.
        """
        self._call_worker = worker
        if not self._active_agent.is_child and self._active_agent.worker is None:
            self._active_agent.worker = worker

    async def _get_organization_id(self) -> int | None:
        """Get and cache the organization ID from workflow run."""
        if self._organization_id is None:
            self._organization_id = (
                await db_client.get_organization_id_by_workflow_run_id(
                    self._workflow_run_id
                )
            )
        return self._organization_id

    def _get_otel_context(self):
        """Extract the OTel Context from the task's TracingContext.

        Returns the turn-level context if available, otherwise the
        conversation-level context, or None.
        """
        tracing_ctx: TracingContext | None = getattr(
            self.call_worker, "_tracing_context", None
        )
        if not tracing_ctx:
            return None
        return tracing_ctx.get_turn_context() or tracing_ctx.get_conversation_context()

    def _conversation_trace_parent(self) -> dict | None:
        """Identify the conversation span so post-call work can nest under it."""
        tracing_ctx: TracingContext | None = getattr(
            self.call_worker, "_tracing_context", None
        )
        context = tracing_ctx.get_conversation_context() if tracing_ctx else None
        if context is None:
            return None
        span_context = otel_trace.get_current_span(context).get_span_context()
        if not span_context.is_valid:
            return None
        return {
            "trace_id": format(span_context.trace_id, "032x"),
            "span_id": format(span_context.span_id, "016x"),
        }

    async def initialize(self):
        # TODO: May be set_node in a separate task so that we return from initialize immediately
        if self._initialized:
            logger.warning(f"{self.__class__.__name__} already initialized")
            return
        try:
            self._initialized = True

            # Helper that encapsulates variable extraction logic
            self._variable_extraction_manager = VariableExtractionManager(self)

            if self._call_dispositions:
                # A cascade agent's extraction client is bound after the
                # pre-call fetch, so resolve it when a disposition is needed.
                self._disposition_extraction_service = DispositionExtractionService(
                    llm_getter=lambda: self.active_agent.variable_extraction_llm,
                    context=self.context,
                    options=self._call_dispositions,
                    template_context=self._call_context_vars,
                )

            # Helper that encapsulates custom tool management
            self._custom_tool_manager = CustomToolManager(self)

            # Loaded here, at call setup, so that stamping a disposition during
            # teardown stays synchronous. A failure to load leaves the identity
            # mapping in place: recording the untranslated disposition is worse
            # than the mapped one but far better than failing the call.
            try:
                self._disposition_mapping = await get_disposition_mapping(
                    await self._get_organization_id()
                )
            except Exception as e:
                logger.error(f"Error loading the organization disposition mapping: {e}")

            # Open persistent MCP server sessions for this call (degrades on failure)
            await self._open_mcp_sessions()

            # Helper that encapsulates context summarization
            if self._context_compaction_enabled:
                self._context_summarization_manager = ContextSummarizationManager(self)

            logger.debug(f"{self.__class__.__name__} initialized")
        except Exception as e:
            logger.error(f"Error initializing {self.__class__.__name__}: {e}")
            raise

    async def _update_llm_context(
        self, system_prompt: str, functions: list[FunctionSchema]
    ):
        """Update LLM settings with the composed system prompt and tool list."""

        # An empty node tool list must clear the previous node's tools before
        # providers update or reconnect their session.
        self.context.set_tools(ToolsSchema(standard_tools=functions))

        # For Gemini Live, set context on the LLM before _update_settings so that
        # _connect (triggered by reconnect) can read tools from it.
        if (
            hasattr(self.active_agent.llm, "_context")
            and not self.active_agent.llm._context
            and self.context
        ):
            self.active_agent.llm._context = self.context

        await self.active_agent.llm._update_settings(
            LLMSettings(system_instruction=system_prompt)
        )

    def _format_prompt(self, prompt: str) -> str:
        """Delegate prompt formatting to the shared workflow.utils implementation."""
        if not prompt:
            return ""
        return render_template(prompt, self._call_context_vars)

    def _update_call_context_variables(self) -> None:
        agent = self.__dict__.get("_active_agent")
        if (
            agent is None
            or agent.prompt_variables.mode != "call_context"
            or self.context is None
        ):
            return
        values = resolve_call_variables(
            prompt_templates(agent.workflow),
            call_variable_context(self._call_context_vars, self._gathered_context),
            include_weekday=agent.prompt_variables.include_weekday,
        )
        update_call_context(self.context.messages, values)

    async def _create_transition_func(
        self,
        name: str,
        transition_to_node: str,
        transition_speech: str | None = None,
        transition_speech_type: str | None = None,
        transition_speech_recording_id: str | None = None,
        *,
        agent: AgentRuntime | None = None,
    ):
        agent = agent or self.active_agent

        async def transition_func(function_call_params: FunctionCallParams) -> None:
            """Inner function that handles the node change tool calls"""
            logger.info(f"LLM Function Call EXECUTED: {name}")
            logger.info(
                f"Function: {name} -> transitioning to node: {transition_to_node}"
            )
            logger.info(f"Arguments: {function_call_params.arguments}")

            try:
                # Perform variable extraction before transitioning to new node
                await self._perform_variable_extraction_if_needed(
                    self.active_agent.current_node,
                    run_in_background=self._run_transition_variable_extraction_in_background,
                )

                # Queue transition speech/audio before switching nodes
                speech_type = transition_speech_type or "text"
                if (
                    speech_type == "audio"
                    and transition_speech_recording_id
                    and self._fetch_recording_audio
                ):
                    logger.info(
                        f"Playing transition audio: {transition_speech_recording_id}"
                    )
                    await self.queue_speech(
                        recording_pk=int(transition_speech_recording_id), mute_user=True
                    )
                elif transition_speech:
                    text = self._format_prompt(transition_speech)
                    if text:
                        await self.queue_text_message(text, mute_user=True)

                # Set context for the new node, so that when the function call result
                # frame is received by LLMContextAggregator and an LLM generation
                # is done, we have updated context and functions
                await self.set_node(transition_to_node, origin_visit_id=agent.visit_id)

                is_end_node = agent.workflow.nodes[transition_to_node].is_end
                if is_end_node:
                    # Register before the tool result can trigger generation.
                    closing_speech = self.speech_playback.expect_response(
                        source=agent.llm
                    )
                    self._mute_pipeline = True

                async def on_context_updated() -> None:
                    """Finish an end node after its response reaches the caller."""
                    if is_end_node:
                        # This callback runs in its own task, leaving input audio,
                        # model generation, and transport playback free to continue.
                        # EndFrame closes realtime sessions; transport draining
                        # alone cannot recover audio the model hasn't sent yet.
                        await closing_speech.wait()
                        if self.agent_can_act(agent):
                            await self.end_call_with_reason(
                                EndTaskReason.END_CALL.value
                            )

                result = {"status": "done"}

                properties = FunctionCallResultProperties(
                    on_context_updated=on_context_updated,
                )

                # Call results callback from the pipecat framework
                # so that a new llm generation can be triggred if
                # required
                await function_call_params.result_callback(
                    result, properties=properties
                )

            except Exception as e:
                logger.error(f"Error in transition function {name}: {e!s}")
                error_result = {"status": "error", "error": str(e)}
                await function_call_params.result_callback(error_result)

        return agent.bind_tool(self, transition_func, is_node_transition=True)

    async def _register_transition_function_with_llm(
        self,
        name: str,
        transition_to_node: str,
        transition_speech: str | None = None,
        transition_speech_type: str | None = None,
        transition_speech_recording_id: str | None = None,
        *,
        agent: AgentRuntime | None = None,
    ):
        agent = agent or self.active_agent
        logger.debug(
            f"Registering function {name} to transition to node {transition_to_node} with LLM"
        )

        # Create transition function
        transition_func = await self._create_transition_func(
            name,
            transition_to_node,
            transition_speech,
            transition_speech_type,
            transition_speech_recording_id,
            agent=agent,
        )

        # Register function with LLM
        agent.register_node_function(
            name,
            transition_func,
            is_node_transition=True,
        )

    async def _register_knowledge_base_function(
        self, document_uuids: list[str], *, agent: AgentRuntime | None = None
    ) -> None:
        """Register knowledge base retrieval function with the LLM.

        Args:
            document_uuids: List of document UUIDs to filter the search by
        """
        logger.debug(
            f"Registering knowledge base retrieval function with {len(document_uuids)} document(s)"
        )

        agent = agent or self.active_agent
        # Bind retrieval to this visit's resolved setup. A transfer can use a
        # different embedding connection, and active_agent may change before a
        # previously registered callback completes.
        if agent.user_config is not None:
            from api.services.configuration.ai_model_configuration import (
                apply_managed_embeddings_base_url,
            )

            embeddings = agent.user_config.embeddings
            provider = getattr(embeddings, "provider", None)
            embedding_settings = {
                "embeddings_api_key": getattr(embeddings, "api_key", None),
                "embeddings_model": getattr(embeddings, "model", None),
                "embeddings_provider": provider,
                "embeddings_base_url": apply_managed_embeddings_base_url(
                    provider=provider,
                    base_url=getattr(embeddings, "base_url", None),
                ),
                "embeddings_endpoint": getattr(embeddings, "endpoint", None),
                "embeddings_api_version": getattr(embeddings, "api_version", None),
            }
        else:
            embedding_settings = {
                "embeddings_api_key": self._embeddings_api_key,
                "embeddings_model": self._embeddings_model,
                "embeddings_base_url": self._embeddings_base_url,
                "embeddings_provider": self._embeddings_provider,
                "embeddings_endpoint": self._embeddings_endpoint,
                "embeddings_api_version": self._embeddings_api_version,
            }

        async def retrieve_kb_func(function_call_params: FunctionCallParams) -> None:
            logger.info("LLM Function Call EXECUTED: retrieve_from_knowledge_base")
            logger.info(f"Arguments: {function_call_params.arguments}")

            try:
                query = function_call_params.arguments.get("query", "")
                organization_id = await self._get_organization_id()

                if not organization_id:
                    raise ValueError(
                        "Organization ID not available for knowledge base retrieval"
                    )

                result = await retrieve_from_knowledge_base(
                    query=query,
                    organization_id=organization_id,
                    document_uuids=document_uuids,
                    limit=3,  # Return top 3 most relevant chunks
                    **embedding_settings,
                    correlation_id=self._call_context_vars.get(
                        MPS_CORRELATION_ID_CONTEXT_KEY
                    ),
                    tracing_context=self._get_otel_context(),
                )

                await function_call_params.result_callback(result)

            except Exception as e:
                logger.error(f"Knowledge base retrieval failed: {e}")
                await function_call_params.result_callback(
                    {"error": str(e), "chunks": [], "query": query, "total_results": 0}
                )

        # Register the function with the LLM
        agent.register_node_function(
            "retrieve_from_knowledge_base", agent.bind_tool(self, retrieve_kb_func)
        )

    async def _perform_variable_extraction_if_needed(
        self,
        node: Node | None,
        run_in_background: bool = True,
    ) -> dict | None:
        """Perform variable extraction if the node has extraction enabled.

        Args:
            node: The node to extract variables from.
            run_in_background: If True, runs extraction as a fire-and-forget task.
                If False, awaits the extraction synchronously.
        """
        if not (node and node.extraction_enabled and node.extraction_variables):
            return

        # Capture the current turn context for otel tracing
        # before creating the background task.
        parent_context = self._get_otel_context()

        extraction_prompt = self._format_prompt(node.extraction_prompt)
        node_variables = [
            variable
            for variable in node.extraction_variables
            if variable.name not in ENGINE_OWNED_CONTEXT_KEYS
        ]
        if not node_variables:
            logger.debug(
                f"No LLM-derived variables configured for node: {node.name}; "
                "skipping variable extraction"
            )
            return None
        extraction_variables = [
            (
                v.model_copy(update={"prompt": self._format_prompt(v.prompt)})
                if v.prompt
                else v
            )
            for v in node_variables
        ]

        async def _do_extraction() -> dict | None:
            try:
                logger.debug(f"Starting variable extraction for node: {node.name}")
                extracted_data = (
                    await self._variable_extraction_manager._perform_extraction(
                        extraction_variables, parent_context, extraction_prompt
                    )
                )
                if not isinstance(extracted_data, dict):
                    logger.warning(
                        f"Variable extraction for node {node.name} returned "
                        f"{type(extracted_data).__name__} instead of dict, "
                        f"skipping update. Data: {extracted_data}"
                    )
                    return None
                requested_names = {variable.name for variable in extraction_variables}
                unexpected_names = extracted_data.keys() - requested_names
                if unexpected_names:
                    logger.warning(
                        f"Variable extraction for node {node.name} returned "
                        f"unrequested keys {sorted(unexpected_names)}; ignoring them"
                    )
                extracted_data = {
                    key: value
                    for key, value in extracted_data.items()
                    if key in requested_names
                }
                # Extraction variable names are author-supplied and nothing
                # validates them against the keys the engine owns. Let one
                # through and it would desynchronise the call's outcome:
                # `call_disposition` would carry the extracted value while
                # `mapped_call_disposition` -- which is what reporting, filters
                # and the PBX write-back all read -- kept the recorded one.
                self._gathered_context.update(
                    {
                        key: value
                        for key, value in extracted_data.items()
                        if key not in ENGINE_OWNED_CONTEXT_KEYS
                    }
                )
                extracted_variables = self._gathered_context.setdefault(
                    "extracted_variables", {}
                )
                extracted_variables.update(extracted_data)
                self._update_call_context_variables()
                logger.debug(
                    f"Variable extraction completed for node: {node.name}. Extracted: {extracted_data}"
                )
                return extracted_data
            except Exception as e:
                metadata = failure_metadata_for_processor(
                    self.active_agent.variable_extraction_llm
                )
                log_failure(
                    classify_exception(
                        e,
                        source=metadata.source,
                        provider=metadata.provider,
                        error_owner=metadata.error_owner,
                    ),
                    organization_id=self._organization_id,
                    workflow_run_id=self._workflow_run_id,
                    node_name=node.name,
                )
                return None

        if run_in_background:
            logger.debug(
                f"Scheduling background variable extraction for node: {node.name}"
            )
            request = None
            if self._defer_final_extraction:
                request = self._snapshot_extraction_request(node)
                request["conversation_history"] = build_conversation_history(
                    self.context
                )
            task = asyncio.create_task(
                _do_extraction(), name=f"variable-extraction:{node.name}"
            )
            self._pending_extraction_tasks.add(task)
            if request is not None:
                self._pending_extraction_requests[task] = request
                task.add_done_callback(
                    lambda done: self._pending_extraction_requests.pop(done, None)
                )
            task.add_done_callback(self._pending_extraction_tasks.discard)
            return None
        else:
            logger.debug(
                f"Performing synchronous variable extraction for node: {node.name}"
            )
            return await _do_extraction()

    async def _await_pending_extractions(self, timeout: float = 30.0) -> None:
        """Await all in-flight background extraction tasks.

        Args:
            timeout: Maximum seconds to wait for pending extractions.
        """
        if not self._pending_extraction_tasks:
            return

        task_names = [t.get_name() for t in self._pending_extraction_tasks]
        logger.debug(
            f"Awaiting {len(self._pending_extraction_tasks)} pending extraction task(s): {task_names}"
        )
        start_time = asyncio.get_event_loop().time()
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*self._pending_extraction_tasks, return_exceptions=True),
                timeout=timeout,
            )
            elapsed = asyncio.get_event_loop().time() - start_time
            # Log any exceptions returned by gather
            for task_name, result in zip(task_names, results):
                if isinstance(result, Exception):
                    logger.error(
                        f"Pending extraction task '{task_name}' failed: {result}"
                    )
            logger.debug(f"All pending extraction tasks completed in {elapsed:.2f}s")
        except asyncio.TimeoutError:
            incomplete = [
                t.get_name() for t in self._pending_extraction_tasks if not t.done()
            ]
            logger.warning(
                f"Timed out waiting for pending extraction tasks after {timeout}s. "
                f"Incomplete: {incomplete}"
            )

    async def flush_variable_extraction(self) -> dict | None:
        """Refresh extracted variables without marking the call finalized.

        This operation is intentionally repeatable. Transfer routing and
        external-PBX field mappings need current conversation values, but a
        failed transfer can return control to the agent and gather more input.
        """
        await self._await_pending_extractions()
        return await self._perform_variable_extraction_if_needed(
            self.active_agent.current_node,
            run_in_background=False,
        )

    async def freeze_final_extraction_standalone(
        self,
        node: Node | None,
        *,
        call_status: str,
        disposition_mapping: dict[str, str],
    ) -> None:
        """Freeze the final extraction on an engine that never owned a pipeline.

        A text chat ended by the user or by inactivity has no running engine --
        every turn builds and tears down its own pipeline -- so ``_end_call``
        never runs for it. This records the same handoff ``_end_call`` records
        for a deferred call, with ``call_status`` as the disposition fallback,
        so the completion worker extracts the node's variables and the
        disposition. Callers persist ``final_extraction_logs`` and
        ``final_extraction_metadata``.
        """
        self.active_agent.current_node = node
        self._disposition_mapping = dict(disposition_mapping)
        self._gathered_context[CALL_DISPOSITION_CONTEXT_KEY] = call_status
        await self._defer_terminal_extraction(
            call_status, should_extract_disposition=True
        )

    def _snapshot_extraction_request(self, node: Node | None) -> dict | None:
        if not (node and node.extraction_enabled and node.extraction_variables):
            return None
        variables = [
            variable.model_copy(update={"prompt": self._format_prompt(variable.prompt)})
            if variable.prompt
            else variable
            for variable in node.extraction_variables
            if variable.name not in ENGINE_OWNED_CONTEXT_KEYS
        ]
        if not variables:
            return None
        agent = self.active_agent
        return {
            "workflow_id": agent.workflow_id,
            "definition_id": agent.definition_id,
            "node_id": node.id,
            "variables": [v.model_dump(mode="json") for v in variables],
            "prompt": self._format_prompt(node.extraction_prompt),
            "cache_static_prompt": extraction_prompt_is_static(
                node.extraction_prompt, node.extraction_variables
            ),
            "model_configuration_snapshot": deepcopy(
                agent.model_configuration_snapshot
            ),
        }

    async def _defer_terminal_extraction(
        self,
        call_status: str,
        should_extract_disposition: bool,
    ) -> None:
        """Freeze unfinished work before releasing the live inference clients."""
        pending = [
            (task, request)
            for task, request in self._pending_extraction_requests.items()
            if not task.done()
        ]
        for task, _ in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*(task for task, _ in pending), return_exceptions=True)
        skipped = call_status in (
            EndTaskReason.PIPELINE_ERROR.value,
            EndTaskReason.VOICEMAIL_DETECTED.value,
            *ANSWER_TERMINAL_REASONS,
        )
        requests = [request for _, request in pending] if not skipped else []
        current = self._snapshot_extraction_request(self.active_agent.current_node)
        if current and not skipped:
            # A transition may still be extracting the active node. Its final
            # request uses the latest conversation and replaces that older work.
            requests = [
                request
                for request in requests
                if request["workflow_id"] != current["workflow_id"]
                or request["definition_id"] != current["definition_id"]
                or request["node_id"] != current["node_id"]
            ]
            requests.append(current)
        options = (
            [
                option.model_copy(
                    update={"description": self._format_prompt(option.description)}
                ).model_dump(mode="json")
                for option in self._call_dispositions
            ]
            if should_extract_disposition and not skipped
            else []
        )
        agent = self.active_agent
        self._final_extraction_snapshot = {
            "version": 1,
            # Read before teardown: the conversation span is gone once the
            # pipeline finishes, and the worker extracts after that.
            "trace_parent": self._conversation_trace_parent(),
            "requests": requests,
            "disposition": {
                "options": options,
                "fallback": self._gathered_context[CALL_DISPOSITION_CONTEXT_KEY],
                "mapping": dict(self._disposition_mapping),
                "workflow_id": agent.workflow_id,
                "definition_id": agent.definition_id,
                "model_configuration_snapshot": deepcopy(
                    agent.model_configuration_snapshot
                ),
            },
        }
        self._final_extraction_metadata = {
            "status": "pending" if requests or options else "skipped",
            "created_at": datetime.now(UTC).isoformat(),
            "definition_id": agent.definition_id,
            "node_ids": [request["node_id"] for request in requests],
        }
        self._final_extraction_done = True

    def final_extraction_metadata(self) -> dict:
        """Return extraction state for the run's completion metadata in extra."""
        return deepcopy(self._final_extraction_metadata)

    def final_extraction_logs(self) -> dict:
        """Return the durable handoff after the conversation's writers have drained."""
        if self._final_extraction_snapshot is None:
            return {}
        return {
            "conversation": normalize_conversation(self.context),
            "final_extraction": deepcopy(self._final_extraction_snapshot),
        }

    async def perform_final_variable_extraction(self) -> None:
        """Perform the one-shot variable extraction used during call disposal.

        Awaits any background extractions still running from previous nodes,
        then runs the current node's extraction inline. Idempotency prevents
        duplicate terminal extraction when multiple teardown paths converge.
        """
        if self._final_extraction_done:
            logger.debug("Final variable extraction already performed; skipping")
            return
        await self.flush_variable_extraction()
        self._final_extraction_done = True

    async def _prepare_node(
        self, agent: AgentRuntime, node: Node, *, apply_settings=True
    ) -> None:
        """Prepare one runtime's prompt and tools without changing the call."""
        manager = (
            self._custom_tool_manager
            if agent is self.active_agent
            else CustomToolManager(self, agent)
        )
        if not node.is_end:
            for edge in node.out_edges:
                await self._register_transition_function_with_llm(
                    edge.get_function_name(),
                    edge.target,
                    edge.transition_speech,
                    edge.data.transition_speech_type,
                    edge.data.transition_speech_recording_id,
                    agent=agent,
                )
        custom_schemas = []
        if node.tool_uuids and manager:
            custom_schemas = await manager.register_handlers(
                node.tool_uuids,
                mcp_tool_filters=getattr(node, "mcp_tool_filters", None),
            )
        if node.document_uuids:
            await self._register_knowledge_base_function(
                node.document_uuids, agent=agent
            )
        cache_enabled = agent.prompt_variables.mode == "call_context"
        format_prompt = self._format_prompt
        if cache_enabled and node_has_jinja_prompt(node, agent.workflow):
            cache_enabled = False
            # A transition can schedule extraction before entering this node.
            # Wait before taking the context snapshot. Cancelling node preparation
            # must leave the call-owned extraction tasks running.
            if self._pending_extraction_tasks:
                _, pending = await asyncio.wait(
                    tuple(self._pending_extraction_tasks),
                    timeout=PROMPT_EXTRACTION_WAIT_SECONDS,
                )
                if pending:
                    logger.bind(node_id=node.id, pending_count=len(pending)).warning(
                        "Rendering Jinja prompt with available values after extraction wait expired"
                    )
            context = call_variable_context(
                self._call_context_vars, self._gathered_context
            )
            format_prompt = partial(render_template, context=context)
        functions = await compose_functions_for_node(
            node=node, custom_tool_schemas=custom_schemas
        )
        prompt = compose_system_prompt_for_node(
            node=node,
            tool_names=[fn.name for fn in functions],
            workflow=agent.workflow,
            format_prompt=format_prompt,
            has_recordings=self._has_recordings,
            prompt_variables=agent.prompt_variables,
        )
        agent.tools = ToolsSchema(standard_tools=functions)
        agent.system_prompt = prompt.text
        configure_cache = getattr(agent.llm, "configure_prompt_cache", None)
        try:
            if configure_cache and not cache_enabled:
                configure_cache(
                    organization_id=0,
                    workflow_id=agent.workflow_id,
                    node_id=node.id,
                    enabled=False,
                )
            if configure_cache and cache_enabled:
                organization_id = await self._get_organization_id()
                if organization_id:
                    configure_cache(
                        organization_id=organization_id,
                        workflow_id=agent.workflow_id,
                        node_id=node.id,
                        enabled=True,
                    )
                    agent.llm.prewarm_prompt_cache(
                        node_id=node.id,
                        system_instruction=prompt.text,
                        tools=agent.tools,
                    )
                    task = asyncio.create_task(
                        self._prewarm_reachable_prompts(agent, node, manager)
                    )
                    self._prompt_prewarm_tasks.add(task)
                    task.add_done_callback(self._prompt_prewarm_tasks.discard)
        except Exception:
            logger.warning(
                "Prompt prewarm unavailable; conversation will use inline requests"
            )
        if agent.recording_router is not None:
            agent.recording_router.set_enabled(prompt.recording_enabled)
        if apply_settings:
            await agent.llm._update_settings(
                LLMSettings(system_instruction=prompt.text)
            )

    async def _prewarm_reachable_prompts(self, agent, node, manager) -> None:
        for target in node.out.values():
            if target.id in agent.prompt_prewarm_nodes or node_has_jinja_prompt(
                target, agent.workflow
            ):
                continue
            agent.prompt_prewarm_nodes.add(target.id)
            try:
                functions = await compose_functions_for_node(
                    node=target, custom_tool_manager=manager
                )
                prompt = compose_system_prompt_for_node(
                    node=target,
                    tool_names=[fn.name for fn in functions],
                    workflow=agent.workflow,
                    format_prompt=self._format_prompt,
                    has_recordings=self._has_recordings,
                    prompt_variables=agent.prompt_variables,
                )
                agent.llm.prewarm_prompt_cache(
                    node_id=target.id,
                    system_instruction=prompt.text,
                    tools=ToolsSchema(standard_tools=functions),
                )
            except Exception as error:
                agent.prompt_prewarm_nodes.discard(target.id)
                # Provider/tool exceptions can contain credentials or prompt
                # values. Keep diagnostics scoped and avoid raw exception text.
                logger.bind(node_id=target.id, error_type=type(error).__name__).warning(
                    "Reachable-node prompt prewarm unavailable"
                )

    async def _setup_llm_context(self, node: Node) -> None:
        agent = self.active_agent
        await self._prepare_node(agent, node, apply_settings=False)
        if agent is self.active_agent:
            self._update_call_context_variables()
            self.context.set_otel_span_name(f"llm-{node.name}")
            await self._update_llm_context(
                agent.system_prompt, agent.tools.standard_tools
            )

    async def set_node(
        self,
        node_id: str,
        emit_transition_event: bool = True,
        *,
        origin_visit_id: str | None = None,
    ):
        """
        Simplified set_node implementation according to v2 PRD.

        Args:
            node_id: Node to enter, in the running agent's graph.
            emit_transition_event: Whether to report the transition to the UI.
            origin_visit_id: The agent visit requesting the change. A request
                from a visit that no longer owns the call is rejected: a tool
                call that landed just as a handoff committed must not move the
                new agent to a node id from the old agent's graph.
        """
        agent = self._active_agent
        if origin_visit_id is not None and origin_visit_id != agent.visit_id:
            logger.debug(
                f"Rejecting node change from retired visit {origin_visit_id}; "
                f"{agent.visit_id} owns the call"
            )
            return

        node = self.active_agent.workflow.nodes[node_id]

        logger.info(
            f"Executing node: name: {node.name} allow_interrupt: {node.allow_interrupt} is_end: {node.is_end}"
        )

        # Track previous node for transition event
        previous_node_name = (
            self.active_agent.current_node.name
            if self.active_agent.current_node
            else None
        )
        previous_node_id = (
            self.active_agent.current_node.id
            if self.active_agent.current_node
            else None
        )

        agent.clear_node_functions()
        # The STT mute filter also needs the current node on static nodes.
        agent.current_node = node

        # Track visited nodes in gathered context for call tags
        nodes_visited = self._gathered_context.setdefault("nodes_visited", [])
        if node.name not in nodes_visited:
            nodes_visited.append(node.name)

        # Send node transition event if callback is provided
        if emit_transition_event and self._node_transition_callback:
            try:
                await self._node_transition_callback(
                    node_id,
                    node.name,
                    previous_node_id,
                    previous_node_name,
                    node.allow_interrupt,
                )
            except Exception as e:
                # Log but don't fail - feedback is non-critical
                logger.debug(f"Failed to send node transition event: {e}")

        # Handle start nodes
        if node.is_start:
            await self._handle_start_node(node)
        # Handle end nodes
        elif node.is_end:
            await self._handle_end_node(node)
        # Handle normal agent nodes
        else:
            await self._handle_agent_node(node)

        # Summarize context in background after non-start node transitions
        # to clean up tool calls from previous nodes
        if previous_node_id is not None and self._context_summarization_manager:
            await self._context_summarization_manager.start()

    async def _handle_start_node(self, node: Node) -> None:
        """Set up context immediately; the answer supervisor owns initial listening."""
        await self._setup_llm_context(node)

    def set_answer_supervisor(self, supervisor, user_aggregator, idle_timeout: float):
        self.answer_supervisor = supervisor
        self.greeting.on_background_turn = supervisor.observe_background_turn
        self._answer_user_aggregator = user_aggregator
        self.call_monitor.bind_user(user_aggregator, idle_timeout=idle_timeout)

    async def handle_answer_supervision(self):
        await handle_answer(self, self.answer_supervisor)

    def get_node_greeting(self, node_id: str) -> tuple[str, str | None] | None:
        """Return the greeting info for a node, or None if not configured.

        Returns:
            A tuple of (greeting_type, value) where:
            - ("text", rendered_text) for text greetings spoken via TTS
            - ("audio", recording primary key) for configured audio greetings
            - ("audio_recording_id", recording ID) for call-level audio overrides
            Or None if no greeting is configured.
        """
        node = self.active_agent.workflow.nodes.get(node_id)
        if not node:
            return None

        # A programmatic override applies only to the workflow entry greeting;
        # greetings on later nodes continue to use their saved configuration.
        if node.is_start:
            override = self.active_agent.greeting_override
            if isinstance(override, dict):
                override_type = override.get("type")
                if override_type == "text":
                    text = override.get("text")
                    if isinstance(text, str) and text.strip():
                        return ("text", self._format_prompt(text))
                elif override_type == "audio":
                    recording_id = override.get("recording_id")
                    if isinstance(recording_id, str) and recording_id.strip():
                        return ("audio_recording_id", recording_id.strip())
                logger.warning(
                    "Ignoring invalid greeting_override; using Start-node greeting"
                )

        greeting_type = node.greeting_type or "text"

        if (
            greeting_type == "audio"
            and node.greeting_recording_id
            and node.greeting_recording_id.strip()
        ):
            return ("audio", node.greeting_recording_id)

        if node.greeting:
            return ("text", self._format_prompt(node.greeting))

        return None

    def get_start_greeting(self) -> tuple[str, str | None] | None:
        """Return the greeting info for the start node, or None if not configured."""
        return self.get_node_greeting(self.active_agent.workflow.start_node_id)

    async def queue_node_opening(
        self,
        *,
        node_id: str,
        previous_node_id: str | None = None,
        generate_if_no_greeting: bool = False,
        origin_visit_id: str | None = None,
        wait_for_playback: bool = False,
        mute_user: bool = False,
        opening_context: LLMContext | None = None,
    ) -> NodeOpeningResult:
        """Queue the opening behavior for a node.

        Recorded openings use call-owned playback while generation prepares.
        Text and generated openings wait for the agent and its node context.
        Cascade openings share the same greeting policy at call startup and
        after agent transfers: the opening node controls interruption, and
        delivered greeting text enters both assistant context and transcript.

        Args:
            node_id: The node being opened.
            previous_node_id: The node just left. Passing the same id as
                ``node_id`` suppresses the configured greeting when resuming
                an existing node, such as a text-chat checkpoint, or when an
                agent transfer is set to continue the conversation.
            generate_if_no_greeting: Ask the LLM for an opening turn when the
                node has no configured greeting.
            origin_visit_id: The agent visit this opening belongs to. An
                opening queued for a visit that is no longer running is
                dropped, so exactly one opening runs per activation.
            wait_for_playback: Await the opening's own output completion.
            mute_user: Hold a mute for the lifetime of the opening.
            opening_context: Isolated context for a provisional generated opening.

        Returns:
            The action ("greeting", "llm", or "none") and its playback handle,
            if tracked. The handle retains the outcome after playback finishes.
        """
        agent = self._active_agent
        if origin_visit_id is not None and origin_visit_id != agent.visit_id:
            logger.debug(
                f"Dropping node opening from retired visit {origin_visit_id}; "
                f"{agent.visit_id} owns the call"
            )
            return NodeOpeningResult("none")

        if previous_node_id != node_id:
            greeting_info = self.get_node_greeting(node_id)
            if self._active_agent is not agent:
                return NodeOpeningResult("none")
            if greeting_info:
                greeting_type, greeting_value = greeting_info
                if (
                    greeting_type
                    not in {
                        "audio",
                        "audio_recording_id",
                    }
                    and not await self.wait_for_generation_ready()
                ):
                    return NodeOpeningResult("none")
                if (
                    greeting_type in {"audio", "audio_recording_id"}
                    and greeting_value
                    and self._fetch_recording_audio
                    and self._transport_output is not None
                ):
                    logger.info(f"Playing audio greeting recording: {greeting_value}")
                    fetch_kwargs = (
                        {"recording_id": greeting_value}
                        if greeting_type == "audio_recording_id"
                        else {"recording_pk": int(greeting_value)}
                    )
                    speech = await self.queue_speech(
                        **fetch_kwargs,
                        append_to_context=True,
                        persist_to_logs=False,
                        mute_user=mute_user,
                        greeting=True,
                        greeting_node=agent.workflow.nodes.get(node_id),
                    )
                    if speech.outcome is not PlaybackOutcome.FAILED:
                        if wait_for_playback:
                            await speech.wait()
                        await self._open_realtime_after_recorded_greeting(speech.text)
                        return NodeOpeningResult("greeting", speech)
                    logger.warning(
                        f"Failed to fetch audio greeting {greeting_value}, "
                        "falling back to LLM generation"
                    )
                elif greeting_value and agent.worker is not None:
                    logger.info("Playing text greeting via TTS")
                    # Completed greeting playback is retained in context so
                    # the LLM knows the caller has already been greeted.
                    if self._is_realtime:
                        # Realtime adapters consume the opening text as a prompt
                        # and generate a response; configured tool text is skipped.
                        speech = self.speech_playback.expect_response(
                            source=agent.llm, mute_user=mute_user, greeting=True
                        )
                        self._configure_greeting(
                            speech, agent.workflow.nodes.get(node_id)
                        )
                        speech.manage_text = False
                        try:
                            await agent.speak(
                                greeting_value,
                                append_to_context=True,
                                persist_to_logs=False,
                            )
                        except BaseException:
                            speech.finish(PlaybackOutcome.FAILED)
                            raise
                    else:
                        speech = await self.queue_speech(
                            greeting_value,
                            append_to_context=True,
                            persist_to_logs=False,
                            mute_user=mute_user,
                            greeting=True,
                            greeting_node=agent.workflow.nodes.get(node_id),
                        )
                    if wait_for_playback:
                        await speech.wait()
                    return NodeOpeningResult("greeting", speech)

        if (
            generate_if_no_greeting
            and agent.llm is not None
            and self.context is not None
        ):
            if not await self.wait_for_generation_ready():
                return NodeOpeningResult("none")
            logger.debug("Queueing initial LLM generation for node opening")
            # Queue after the voicemail detector in the live pipeline so the
            # detector can gate initial generations when needed.
            speech = self.speech_playback.expect_response(
                source=agent.llm,
                mute_user=mute_user,
                greeting=True,
            )
            if speech is not None:
                self._configure_greeting(speech, agent.workflow.nodes.get(node_id))
                speech.manage_text = not self._is_realtime
            try:
                self.expect_response()
                await agent.run_llm(opening_context or self.context)
            except BaseException:
                if speech:
                    speech.finish(PlaybackOutcome.FAILED)
                raise
            if wait_for_playback:
                await speech.wait()
            return NodeOpeningResult("llm", speech)

        return NodeOpeningResult("none")

    def _configure_greeting(self, speech: SpeechPlayback, node: Node | None) -> None:
        speech.context = self.context
        speech.connection_started_at = self.opening.deadline.armed_at
        if node is not None:
            # Playback may start before generation enters the node.
            speech.log_context.update(node_id=node.id, node_name=node.name)
        speech.allow_interrupt = getattr(node, "allow_greeting_interrupt", True)
        speech.interrupt_min_words = getattr(node, "greeting_interrupt_min_words", 2)
        speech.log_context["pipeline_type"] = (
            "realtime" if self._is_realtime else "cascade"
        )
        speech.log_context["interruption_mode"] = (
            "disabled"
            if not speech.allow_interrupt
            else "provider"
            if self._is_realtime
            else "word_count"
        )
        logger.bind(**speech.log_context).info(
            "Greeting requested: speech_id={} allow_interrupt={} requested_min_words={}",
            speech.id,
            speech.allow_interrupt,
            speech.interrupt_min_words,
        )
        if self._is_realtime and speech.allow_interrupt:
            logger.info(
                "Realtime greeting uses provider interruption detection; "
                "the configured word threshold ({}) is unsupported",
                speech.interrupt_min_words,
            )

    async def _open_realtime_after_recorded_greeting(
        self, transcript: str | None
    ) -> None:
        """Hand the opening turn to a realtime service after a recording.

        Realtime providers seed their session, and open their caller-audio
        gate, off the opening turn the engine gives them. A recorded greeting
        is queued straight to the output transport, so without this the
        session stays unseeded and Gemini Live discards every caller frame -
        the bot greets, then never answers.

        The transcript goes with it because the handoff happens while the
        recording is still playing: the assistant aggregator only commits it
        to ``LLMContext`` once playback drains, which is too late to be part
        of the provider's session seed. Waiting for that commit instead would
        leave the caller unheard for the length of the greeting, and an
        interruptible node does not mute them.

        A no-op for text LLMs, which hold no session and re-read the context
        on every generation.
        """
        handle_prerecorded_greeting = getattr(
            self.active_agent.llm, "handle_prerecorded_greeting", None
        )
        if handle_prerecorded_greeting is None:
            return
        # Seeding a stateful session needs the node's prompt and tools even
        # though the recording itself can already be playing on the call.
        if not await self.wait_for_generation_ready():
            return
        await handle_prerecorded_greeting(self.context, transcript)

    async def release_opening_input(self, speech: SpeechPlayback | None = None) -> None:
        """Release retained caller input once the selected backend can accept it."""
        gate = self.opening.input_gate
        if gate is None:
            return
        try:
            if not await self.wait_for_generation_ready():
                return
            if self._is_realtime:
                service = self.active_agent.llm
                async with asyncio.timeout(INITIAL_AGENT_STARTUP_TIMEOUT_SECONDS):
                    await service.wait_for_input_ready()
            if speech is not None and not speech.allow_interrupt:
                await speech.wait()
            if not self.is_call_disposed():
                await gate.release()
        except Exception:  # noqa: BLE001 - failed readiness must terminate the call
            logger.exception("Could not release opening caller input")
            if not self.is_call_disposed():
                await self.end_call_with_reason(EndTaskReason.PIPELINE_ERROR.value)

    async def _handle_end_node(self, node: Node) -> None:
        """Handle end node execution."""
        # Setup LLM context with prompts and functions.
        await self._setup_llm_context(node)

    async def _handle_agent_node(self, node: Node) -> None:
        """Handle agent node execution."""
        # Setup LLM context with prompts and functions.
        await self._setup_llm_context(node)

    def set_call_disposition(self, disposition: str) -> None:
        """Fix the call's disposition ahead of teardown.

        ``end_call_with_reason`` falls back to its own ``call_status`` only when
        no disposition has been recorded, so an outcome already known to be
        final before the pipeline winds down has to be stamped here.

        An external-PBX transfer is the case that needs it. The PBX pulls the
        customer off our media leg within ~100ms of its transfer API returning,
        so ``on_client_disconnected`` fires while the transfer handler is still
        waiting out its post-handoff settle delay. Whichever path reaches
        ``end_call_with_reason`` first wins the disposition and the other is a
        no-op, so without this the completed transfer is recorded as a user
        hangup.
        """
        self._gathered_context[CALL_DISPOSITION_CONTEXT_KEY] = disposition
        self._gathered_context["mapped_call_disposition"] = self.map_disposition(
            disposition
        )

    def refine_call_disposition(
        self,
        fallback_disposition: str,
        extracted_disposition: str | None,
    ) -> None:
        """Replace the mechanical fallback with a classified business outcome.

        ``end_call_with_reason`` initially copies ``call_status`` into
        ``call_disposition``. Only the dedicated disposition service may refine
        it; ordinary node extractions are deliberately not consulted.

        A no-op whenever the fallback changed while classification was running
        or the service returned no supported disposition.
        """
        if (
            not extracted_disposition
            or self._gathered_context.get(CALL_DISPOSITION_CONTEXT_KEY)
            != fallback_disposition
        ):
            return

        logger.info(
            f"Refining call disposition: {fallback_disposition} -> "
            f"{extracted_disposition}"
        )
        self.set_call_disposition(extracted_disposition)
        self.record_call_tags([extracted_disposition])

    def map_disposition(self, disposition: str | None) -> str | None:
        """Translate ``disposition`` through the organization's mapping.

        Public because the external-PBX transfer path records the call's outcome
        on the PBX before it is stamped here -- it needs the same translation
        this engine will apply, and must not resolve it a second way.
        """
        return apply_disposition_mapping(self._disposition_mapping, disposition)

    def record_context(self, values: Mapping[str, object]) -> None:
        """Merge caller-supplied values into the call's gathered context.

        The engine owns this dict for the life of the call. Teardown handlers
        add to it through here rather than mutating a snapshot they took
        earlier, so there is one copy of the truth to read and persist at the
        end instead of several that have to be reconciled.
        """
        self._gathered_context.update(values)
        self._update_call_context_variables()

    def record_call_tags(self, tags: Iterable[str] = ()) -> None:
        """Add call tags, along with any carried by ``tag_*`` context keys.

        A workflow author can name an extraction variable ``tag_something`` to
        turn its value into a call tag. Those arrive through the extraction
        merge, so promoting them belongs here, next to the tags the engine
        records itself. Idempotent, so teardown paths may call it more than
        once.
        """
        call_tags = self._gathered_context.setdefault("call_tags", [])
        promoted = [
            value
            for key, value in self._gathered_context.items()
            if key.startswith("tag_") and isinstance(value, str)
        ]
        for tag in (*tags, *promoted):
            if tag and tag not in call_tags:
                call_tags.append(tag)

    async def end_call_with_reason(
        self, call_status: str, abort_immediately: bool = False
    ):
        """Own teardown outside any child tool that retirement may cancel."""
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(
                self._end_call(call_status, abort_immediately), name="call-shutdown"
            )
        await asyncio.shield(self._shutdown_task)

    async def wait_for_call_shutdown(self) -> None:
        """Wait for teardown started by ``end_call_with_reason`` to finish."""
        if self._shutdown_task is not None:
            await asyncio.shield(self._shutdown_task)

    async def _end_call(
        self,
        call_status: str,
        abort_immediately: bool = False,
    ):
        """End the pipeline and record its status and business outcome.

        Args:
            call_status: Observable call-termination mechanism.
            abort_immediately: Queue a cancellation instead of a graceful end.
        """
        if self._call_disposed:
            logger.debug(f"Call already Disposed: {self._call_disposed}")
            return

        self._call_disposed = True
        await self.opening.close()
        await self.cancel_initial_agent_startup()
        prewarm_tasks = list(self.__dict__.get("_prompt_prewarm_tasks", ()))
        for task in prewarm_tasks:
            task.cancel()
        await asyncio.gather(*prewarm_tasks, return_exceptions=True)
        self.speech_playback.cancel_all()

        farewell_task = self._pending_farewell_task
        if farewell_task and farewell_task is not asyncio.current_task():
            farewell_task.cancel()

        # Mute the pipeline
        self._mute_pipeline = True
        await self.greeting.flush()

        # Workflow control is no longer valid. Ordinary tools have a separate
        # owner and keep running while their pipeline waiters are torn down.
        await asyncio.gather(
            *(
                agent.cancel_tools()
                for agent in [
                    self.active_agent,
                    self.pending_agent,
                    *self._retired_agents,
                ]
                if agent is not None
            )
        )

        # Invalidate any handoff before retiring workers, so no later phase
        # can activate an agent into a call that is ending.
        coordinator = self.__dict__.get("_transfer_coordinator")
        if coordinator is not None:
            await coordinator.invalidate(call_status)

        await self.finish_tool_calls()

        # The call status is the observed termination mechanism. It is never
        # generated by an LLM.
        self._gathered_context[CALL_STATUS_CONTEXT_KEY] = call_status

        # Prefer a business outcome already recorded during the call -- by an
        # end-call tool or a transfer. Otherwise the mechanical status is the
        # disposition fallback.
        #
        # Stamped before the extraction below rather than after it, so that a
        # call always carries an outcome even when that extraction times out or
        # comes back with nothing. `refine_call_disposition` upgrades it once
        # the extraction has actually landed.
        recorded_disposition = self._gathered_context.get(
            CALL_DISPOSITION_CONTEXT_KEY, ""
        )
        should_extract_disposition = not bool(recorded_disposition)
        call_disposition = (
            recorded_disposition or self._gathered_context[CALL_STATUS_CONTEXT_KEY]
        )
        self._gathered_context[CALL_DISPOSITION_CONTEXT_KEY] = call_disposition
        # A dict lookup against the mapping loaded in `initialize`, not a DB
        # round trip -- see `_disposition_mapping`.
        self._gathered_context["mapped_call_disposition"] = self.map_disposition(
            call_disposition
        )

        # Tagged with the untranslated disposition. Tags are Dograh's own
        # vocabulary -- `user_speech`, `not_connected` -- and are what the
        # mapping-less view of a run is read from.
        self.record_call_tags([call_disposition])

        if self._defer_final_extraction:
            await self._defer_terminal_extraction(
                call_status, should_extract_disposition
            )
        elif call_status not in (
            EndTaskReason.PIPELINE_ERROR.value,
            EndTaskReason.VOICEMAIL_DETECTED.value,
            *ANSWER_TERMINAL_REASONS,
        ):
            # Finish ordinary node extraction, then classify the call outcome
            # independently when the mechanical status is only a fallback.
            # Bound both calls together so a stuck LLM cannot hold the call open.
            extracted_disposition = None
            try:
                async with asyncio.timeout(FINAL_EXTRACTION_TIMEOUT_SECONDS):
                    await self.perform_final_variable_extraction()
                    if (
                        should_extract_disposition
                        and self._disposition_extraction_service is not None
                    ):
                        extracted_disposition = (
                            await self._disposition_extraction_service.extract(
                                parent_context=self._get_otel_context(),
                                organization_id=self._organization_id,
                                workflow_run_id=self._workflow_run_id,
                            )
                        )
            except asyncio.TimeoutError:
                logger.warning(
                    f"Final extraction did not finish within "
                    f"{FINAL_EXTRACTION_TIMEOUT_SECONDS}s; keeping the recorded "
                    f"disposition '{call_disposition}'"
                )
            if should_extract_disposition:
                self.refine_call_disposition(
                    call_disposition,
                    extracted_disposition,
                )

        # Agent workers are shut down before the call pipeline, and waited for.
        # A terminal frame queued below travels this worker's pipeline and
        # nothing else, so a child left running would be cancelled later by the
        # runner -- losing its last audio and its usage metrics -- instead of
        # draining into a transport that is still up.
        await self.retire_agents(
            call_status, drain=not abort_immediately and self.generation_ready
        )

        # One run row anchors the call, so which agents it visited, on which
        # definitions and models, is recorded on its gathered context. Written
        # after retirement so every visit carries its exit. Without this a
        # transferred call reports only the agent it started on.
        if self.__dict__.get("_agent_visits") or self.active_agent.is_child:
            self._gathered_context["agent_visits"] = self.agent_visits

        frame_to_push = (
            CancelFrame(reason=call_status)
            if abort_immediately
            else EndFrame(reason=call_status)
        )

        # No persist here. This used to write the gathered context before
        # queueing the frame, because the pipeline could be cancelled out from
        # under this coroutine and `on_pipeline_finished` would then write a
        # snapshot taken before the extraction landed. In-pipeline
        # cancellations now funnel back through this method (see
        # TerminationFunnelProcessor), so the frame below is what ends the
        # pipeline and `on_pipeline_finished` cannot run until it does -- one
        # write, of the finished context, is enough. Hangup strategies read
        # only keys recorded at call setup or at transfer time, never the
        # terminal extraction.
        logger.info(
            f"Finishing run with call status: {call_status}, disposition: "
            f"{self._gathered_context.get(CALL_DISPOSITION_CONTEXT_KEY, call_disposition)} "
            f"queueing frame {frame_to_push}"
        )
        await self.call_worker.queue_frame(frame_to_push)

    async def queue_speech(
        self,
        text: str | None = None,
        *,
        audio: bytes | None = None,
        recording_pk: int | None = None,
        recording_id: str | None = None,
        transcript: str | None = None,
        append_to_context: bool = False,
        persist_to_logs: bool = True,
        mute_user: bool = False,
        timeout: float = 35,
        greeting: bool = False,
        greeting_node: Node | None = None,
        origin_agent: AgentRuntime | None = None,
        can_queue: Callable[[], bool] | None = None,
    ) -> SpeechPlayback:
        """Queue one message and return its independently owned playback result.

        Recording preparation is bounded and happens before acquiring a mute.
        Text and audio boundaries follow the same route as their message, so
        completion acknowledges output rather than unrelated bot activity.
        Playback ownership and its timeout start before preparation, so a
        greeting can be interrupted while its recording is still loading.
        """
        from pipecat.frames.frames import TTSSpeakFrame

        if (
            sum(
                value is not None for value in (text, audio, recording_pk, recording_id)
            )
            != 1
        ):
            raise ValueError("Provide exactly one speech source")

        speech = self.speech_playback.create(timeout=timeout, greeting=greeting)
        if greeting:
            self._configure_greeting(
                speech, greeting_node or self.active_agent.current_node
            )

        def completed(outcome):
            speech.finish(outcome)
            return speech

        try:
            if self.is_call_disposed():
                return completed(PlaybackOutcome.CLOSED)
            if can_queue is not None and not can_queue():
                return completed(PlaybackOutcome.SKIPPED)
            if text is not None and (self._is_realtime or not text.strip()):
                return completed(PlaybackOutcome.SKIPPED)
            if recording_pk is not None or recording_id is not None:
                if not self._fetch_recording_audio or self._transport_output is None:
                    return completed(PlaybackOutcome.FAILED)
                try:
                    async with asyncio.timeout(10):
                        recording = await self._fetch_recording_audio(
                            **(
                                {"recording_pk": recording_pk}
                                if recording_pk is not None
                                else {"recording_id": recording_id}
                            )
                        )
                    if recording is None:
                        return completed(PlaybackOutcome.FAILED)
                    audio, transcript = recording.audio, recording.transcript
                except Exception:
                    logger.warning("Could not prepare recorded speech")
                    return completed(PlaybackOutcome.FAILED)

            if self.is_call_disposed():
                return completed(PlaybackOutcome.CLOSED)
            if can_queue is not None and not can_queue():
                return completed(PlaybackOutcome.SKIPPED)
            speech_agent = origin_agent or self.active_agent
            frames = []
            if greeting:
                append_to_context = False
                persist_to_logs = False
            if text is not None:
                if not await self.wait_for_generation_ready():
                    return completed(PlaybackOutcome.CLOSED)
                if speech_agent.worker is None:
                    return completed(PlaybackOutcome.FAILED)
                queue_frame = speech_agent.queue_frame
                frames.append(
                    TTSSpeakFrame(
                        text,
                        append_to_context=append_to_context,
                        persist_to_logs=persist_to_logs,
                    )
                )
            else:
                if not audio or self._transport_output is None:
                    return completed(PlaybackOutcome.FAILED)
                queue_frame = self._transport_output.queue_frame

                async def collect(frame):
                    frames.append(frame)

                await play_audio(
                    audio,
                    sample_rate=(
                        self._audio_config.pipeline_sample_rate
                        if self._audio_config
                        else 16000
                    ),
                    queue_frame=collect,
                    transcript=transcript,
                    append_to_context=append_to_context,
                    persist_to_logs=persist_to_logs,
                )

            if speech.done:
                return speech
            if can_queue is not None and not can_queue():
                return completed(PlaybackOutcome.SKIPPED)
            speech.text = text if text is not None else (transcript or "")
            if greeting and audio is not None:
                sample_rate = (
                    self._audio_config.pipeline_sample_rate
                    if self._audio_config
                    else 16000
                )
                speech.recording_duration = len(audio) / (sample_rate * 2)
                speech.timing_source = "estimated" if transcript else "unavailable"
            speech.mute_user = mute_user
            await queue_frame(SpeechBoundaryFrame(speech.id, beginning=True))
            for frame in frames:
                await queue_frame(frame)
            await queue_frame(SpeechBoundaryFrame(speech.id, beginning=False))
        except BaseException:
            speech.finish(PlaybackOutcome.FAILED)
            raise
        return speech

    async def queue_text_message(
        self, text: str, *, append_to_context: bool = False, mute_user: bool = False
    ) -> bool:
        """Queue a message whose caller does not need to await playback."""
        speech = await self.queue_speech(
            text, append_to_context=append_to_context, mute_user=mute_user
        )
        return speech.outcome not in (
            PlaybackOutcome.FAILED,
            PlaybackOutcome.SKIPPED,
            PlaybackOutcome.CLOSED,
        )

    def defer_end_call_until_bot_playback(
        self, reason: str, fallback_secs: float = 8.0
    ) -> bool:
        """Arm a terminal farewell before its prompt is delivered.

        Claim the next generated response before the prompt is pushed, then let
        one background task wait for it to play. Realtime services return
        audio asynchronously, so ending the call as soon as the prompt is
        queued closes the session before the caller hears the goodbye. The
        speech's own deadline bounds a response that never arrives, and other
        termination paths can still win during the wait.
        """
        if self._call_disposed or self._pending_farewell_task is not None:
            return False

        agent = self.active_agent
        try:
            speech = self.speech_playback.expect_response(
                source=agent.llm if agent is not None else None,
                timeout=fallback_secs,
            )
        except RuntimeError:
            # Another generated response already owns the next output, so
            # there is nothing this farewell can wait on.
            logger.warning("Idle farewell could not claim a response; ending call")
            speech = None

        self._mute_pipeline = True
        self._pending_farewell_task = asyncio.create_task(
            self._end_call_after_bot_playback(reason, speech),
            name="idle-farewell-playback",
        )
        return True

    async def _end_call_after_bot_playback(
        self, reason: str, speech: SpeechPlayback | None
    ) -> None:
        try:
            if speech is not None and not await speech.wait():
                logger.warning(
                    f"Idle farewell did not play ({speech.outcome}); ending call"
                )

            # Detach before termination so it cannot cancel its own extraction
            # or terminal frame. Those have a separate lifetime and timeout.
            self._pending_farewell_task = None
            try:
                await self.end_call_with_reason(reason)
            except Exception as e:
                # This task is unawaited. `_end_call` sets `_call_disposed`
                # and `_shutdown_task` before extraction / `queue_frame`, so
                # a later retry is a no-op and the user stays muted unless
                # those are cleared and a terminal frame still goes out.
                logger.opt(exception=True).error(
                    "Idle farewell termination failed: {}", e
                )
                self._call_disposed = False
                self._shutdown_task = None
                await self.end_call_with_reason(
                    EndTaskReason.PIPELINE_ERROR.value,
                    abort_immediately=True,
                )
        finally:
            if self._pending_farewell_task is asyncio.current_task():
                self._pending_farewell_task = None

    async def should_mute_user(self, frame: "Frame") -> bool:
        """
        Callback for CallbackUserMuteStrategy to determine if the user should be muted.

        This method tracks bot speaking state from frames and mutes the user when:
        - The pipeline is being shut down (_mute_pipeline is True), OR
        - A pending speech operation requested muting, OR
        - After answer supervision, the bot is speaking and the current node
          has allow_interrupt=False

        Returns:
            True if the user should be muted, False otherwise.
        """
        # Track bot speaking state from frames
        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_is_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_is_speaking = False

        # Always mute if pipeline is shutting down
        if self._mute_pipeline:
            return True

        # Mute while queued speech (transition/tool message) is pending or playing
        if self.speech_playback.mutes_user:
            return True

        if self.speech_playback.greeting_pending or self.greeting.awaiting_turn:
            return False

        # Keep caller turns live while a committed answer verdict waits for the
        # greeting to finish. The supervisor's gate still holds their inference.
        if self.answer_supervisor and self.answer_supervisor.blocks_workflow:
            return False

        # Mute if bot is speaking and current node doesn't allow interruption
        if self._bot_is_speaking and self.active_agent.current_node:
            # If we should not allow interruption, mute the pipeline
            if not self.active_agent.current_node.allow_interrupt:
                return True

        return False

    def should_interrupt_user_turn(self) -> bool:
        """Greeting word thresholds are enforced by the active start strategy."""
        if self.speech_playback.greeting_pending:
            return self.speech_playback.greeting.allow_interrupt
        return (
            self.answer_supervisor is None or not self.answer_supervisor.blocks_workflow
        )

    async def interrupt_screening_reply(self) -> bool:
        """Stop screening playback before greeting the human who picked up."""
        await self._answer_user_aggregator.broadcast_interruption()
        return await self.drain_call_pipeline()

    async def _on_user_idle(self, attempt: int) -> None:
        await engine_callbacks.handle_user_idle(
            self, self.call_monitor.user_aggregator, attempt
        )

    def create_max_duration_callback(self):
        """
        This callback is called when the call duration exceeds the max duration.
        We use this to send the EndTaskFrame.
        """
        return engine_callbacks.create_max_duration_callback(self)

    def create_generation_started_callback(self, visit_id: str | None = None):
        """
        This callback is called when a new generation starts.
        This is used to reset the flags that control the flow of the engine.

        Args:
            visit_id: The agent visit whose generation stage this belongs to.
                A retired agent finishing its last generation must not reset
                the reference text the running agent is building.
        """
        return engine_callbacks.create_generation_started_callback(
            self, visit_id=visit_id
        )

    def create_llm_text_frame_callback(self, visit_id: str | None = None):
        """Return the text accumulator for one agent visit's generation stage."""

        async def accumulate(text: str) -> None:
            await self.handle_llm_text_frame(text, visit_id=visit_id)

        return accumulate

    def owns_generation(self, visit_id: str | None) -> bool:
        """Whether ``visit_id`` is the agent currently owning the call."""
        return visit_id is None or visit_id == self._active_agent.visit_id

    def create_aggregation_correction_callback(self) -> Callable[[str], str]:
        """Create a callback that corrects corrupted aggregation using reference text."""
        return engine_callbacks.create_aggregation_correction_callback(self)

    def set_context(self, context: LLMContext) -> None:
        """Set the LLM context.

        This allows setting the context after the engine has been created,
        which is useful when the context needs to be created after the engine.
        """
        self.context = context

    # ------------------------------------------------------------------
    # Agent lifecycle
    #
    # The engine alone authorizes agent activation, context replacement and
    # call completion. `AgentTransferCoordinator` sequences a handoff; every
    # step that changes who owns the call comes back through here.
    # ------------------------------------------------------------------

    def set_agent_factory(self, factory) -> None:
        """Enable in-call agent transfer by supplying a runtime factory."""
        self._agent_factory = factory

    @property
    def agent_transfer_enabled(self) -> bool:
        """Whether this call can hand the caller to another agent.

        True for every cascade call. False only in realtime, where the tool
        still registers but refuses, so the agent tells the caller rather than
        failing silently.
        """
        return self.__dict__.get("_agent_factory") is not None

    @property
    def transfer_coordinator(self):
        """The call's handoff coordinator, created on first use."""
        if self._transfer_coordinator is None:
            from api.services.workflow.agent_transfer import AgentTransferCoordinator

            self._transfer_coordinator = AgentTransferCoordinator(self)
        return self._transfer_coordinator

    @property
    def transfer_in_progress(self) -> bool:
        """Whether a handoff is running, including the destination's opening."""
        coordinator = self.__dict__.get("_transfer_coordinator")
        return coordinator is not None and coordinator.in_progress

    @property
    def agent_visits(self) -> list[dict]:
        """One record per agent visit, oldest first, including the live one."""
        return [*self.__dict__.get("_agent_visits", []), self.active_agent.describe()]

    @property
    def hold_audio_sample_rate(self) -> int:
        """Sample rate for ringer audio queued straight to the transport."""
        if self._audio_config:
            return self._audio_config.transport_out_sample_rate
        return 8000

    @property
    def transport_output_queue_frame(self):
        """Frame sink that reaches the caller without passing through STT."""
        return self._transport_output.queue_frame

    def _notify_agent_configured(self, config) -> None:
        """Observe only the finalized first visit or a committed destination."""
        if self._on_agent_configured is not None and config is not None:
            try:
                self._on_agent_configured(config)
            except Exception as exc:  # noqa: BLE001 - telemetry cannot abort a handoff
                logger.warning(
                    "Agent configuration observer failed: {}", type(exc).__name__
                )

    def finalize_initial_agent(self, user_config) -> None:
        """Bind the first visit's services once the pre-call fetch has settled.

        A cascade agent's LLM and TTS are created here from the configuration
        the fetch may have patched; a realtime agent's service is call-owned
        and already in the pipeline. Both record what actually runs on the
        call context for post-call analytics.
        """
        agent = self._active_agent
        if agent.is_child:
            if self._agent_factory is None:
                raise RuntimeError("Cannot build the initial agent without a factory")
            self._agent_factory.populate(agent, user_config=user_config)
        self._call_context_vars["runtime_configuration"] = dict(
            agent.runtime_configuration
        )

        self._notify_agent_configured(user_config)

    async def start_initial_agent(self, timeout: float = 10.0) -> bool:
        """Attach and activate the agent the call starts on.

        Runs once the call pipeline is up, so the agent's worker joins the
        call's conversation trace and the runner is there to start it. A
        no-op when the first agent runs in the call worker itself.
        """
        agent = self._active_agent
        if not agent.is_child:
            return True
        if self._agent_factory is None or self._call_worker is None:
            logger.error("Cannot start the initial agent without a factory")
            return False

        await self._agent_factory.attach(agent)
        if agent.worker is None or agent.retired:
            return False
        if not await agent.wait_until_started(timeout=timeout):
            return False
        return await self.activate_agent(agent, timeout=timeout)

    def begin_initial_agent_startup(self) -> None:
        """Prepare generation while call-owned playback and recognition continue."""
        if self._initial_agent_startup is None and not self.is_call_disposed():
            self._initial_agent_startup = asyncio.create_task(
                self._prepare_initial_agent(), name="initial-agent-startup"
            )

    async def _prepare_initial_agent(self) -> bool:
        try:
            async with asyncio.timeout(INITIAL_AGENT_STARTUP_TIMEOUT_SECONDS):
                started = await self.start_initial_agent()
                if self.is_call_disposed():
                    return False
                if not started:
                    raise RuntimeError("Initial agent never became ready")
                await self.set_node(self.active_agent.workflow.start_node_id)
                return not self.is_call_disposed()
        except Exception:  # noqa: BLE001 - all provider/setup failures must end the call
            logger.exception("Initial agent preparation failed")
            if not self.is_call_disposed():
                await self.end_call_with_reason(EndTaskReason.PIPELINE_ERROR.value)
            return False

    async def wait_for_generation_ready(self) -> bool:
        """Wait at a generation boundary without cancelling shared preparation."""
        task = self.__dict__.get("_initial_agent_startup")
        if task is not None:
            try:
                if not await asyncio.shield(task):
                    return False
            except asyncio.CancelledError:
                if task.cancelled():
                    return False
                raise
        return not self.is_call_disposed()

    @property
    def generation_ready(self) -> bool:
        task = self.__dict__.get("_initial_agent_startup")
        return task is None or (
            task.done()
            and not task.cancelled()
            and task.exception() is None
            and task.result()
        )

    async def cancel_initial_agent_startup(self) -> None:
        task = self.__dict__.get("_initial_agent_startup")
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def build_agent(self, *, workflow_id: int, visit_id: str) -> AgentRuntime:
        """Build a destination agent and attach it to the call, inactive."""
        if self._agent_factory is None:
            from api.services.pipecat.agent_runtime_factory import AgentBuildError

            raise AgentBuildError(
                "transfer_unavailable",
                "This call was not set up to transfer between agents",
            )
        runtime = await self._agent_factory.build(
            workflow_id=workflow_id, visit_id=visit_id
        )
        self._pending_agent = runtime
        return runtime

    async def prepare_agent(self, runtime: AgentRuntime) -> None:
        await self._open_mcp_sessions(runtime)
        node = runtime.workflow.nodes[runtime.workflow.start_node_id]
        await self._prepare_node(runtime, node)
        runtime.current_node = node

    def commit_agent(self, runtime: AgentRuntime, snapshot) -> None:
        """The only handoff commit point. No awaits and no provider work."""
        from api.services.workflow.agent_handoff_context import (
            complete_handoff_message,
        )

        self.context.set_messages([complete_handoff_message(self.context, snapshot)])
        self.context.set_tools(runtime.tools)
        self.context.set_otel_span_name(f"llm-{runtime.current_node.name}")
        runtime.entered_at = time.time()
        self.install_agent(runtime, previous=self.active_agent)
        self._update_call_context_variables()
        self._custom_tool_manager = CustomToolManager(self, runtime)
        self._agent_on_hold = False
        nodes = self._gathered_context.setdefault("nodes_visited", [])
        if runtime.current_node.name not in nodes:
            nodes.append(runtime.current_node.name)
        self._notify_agent_configured(runtime.user_config)
        logger.info(
            f"[transfer] installed {runtime.visit_id}: "
            "conversation handed over as one transcript message"
        )

    async def retune_agent_stt(self, runtime: AgentRuntime) -> None:
        """Update recognition for the committed visit before its opening."""
        if self._agent_factory is not None:
            await self._agent_factory.retune_stt_for(runtime)

    async def notify_agent_entered(self, runtime: AgentRuntime) -> None:
        node = runtime.current_node
        if self._node_transition_callback:
            try:
                await self._node_transition_callback(
                    node.id, node.name, None, None, node.allow_interrupt
                )
            except Exception as error:
                logger.debug(f"Failed to send agent transition event: {error}")

    @property
    def selected_visit_id(self) -> str | None:
        return None if self._agent_on_hold else self.active_agent.visit_id

    def agent_can_act(self, runtime: AgentRuntime) -> bool:
        return not self._call_disposed and self.selected_visit_id == runtime.visit_id

    def agent_can_generate(self, runtime: AgentRuntime) -> bool:
        """Allow the selected agent's turns once a handoff reaches its opening.

        The handoff still owns its request until the opening has been queued,
        but tool results during that opening must be able to run the LLM again.
        """
        from api.services.workflow.agent_transfer import TransferPhase

        coordinator = self._transfer_coordinator
        return self.agent_can_act(runtime) and (
            not self.transfer_in_progress or coordinator.phase is TransferPhase.OPENING
        )

    def install_agent(
        self,
        runtime: AgentRuntime,
        *,
        previous: AgentRuntime | None = None,
        previous_exit_reason: str = "transferred",
    ) -> None:
        """Make ``runtime`` the agent that owns the call.

        Closes the previous visit into the call's history rather than
        discarding it: usage, nodes visited and outcome are per visit and are
        all reported at the end of the call. The exit is stamped here, before
        the history entry is taken, so the record is not a snapshot of a visit
        that had not ended yet.
        """
        if previous is not None and previous is not runtime:
            previous.exited_at = previous.exited_at or time.time()
            previous.exit_reason = previous.exit_reason or previous_exit_reason
            self._agent_visits.append(previous.describe())
            self._retired_agents.append(previous)
        self._active_agent = runtime
        self._pending_agent = None

    def discard_pending_agent(self, runtime: AgentRuntime) -> None:
        """Forget a destination that was prepared but never took the call.

        Its worker is released by the caller; this drops the engine's handle
        so `pending_agent` does not keep reporting a retired agent, and
        teardown does not try to shut it down a second time.
        """
        if self._pending_agent is runtime:
            self._pending_agent = None

    async def activate_agent(self, runtime: AgentRuntime, *, timeout: float) -> bool:
        """Let ``runtime`` back into the conversation and confirm it took.

        An inactive worker is handed no frames from the bus, so activation is
        what actually connects an agent to the caller. It only takes effect
        once the worker has started, which is why this confirms rather than
        assuming the message was enough.
        """
        self._bind_call_monitor(runtime)
        if not runtime.is_child or self._call_worker is None:
            return True

        await self._call_worker.activate_worker(runtime.worker.name)

        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if runtime.worker.active:
                logger.info(f"Agent visit {runtime.visit_id} activated")
                return True
            await asyncio.sleep(0.01)
        logger.warning(
            f"Agent visit {runtime.visit_id} did not activate within {timeout}s"
        )
        return False

    async def deactivate_agent(self, runtime: AgentRuntime) -> None:
        """Take ``runtime`` out of the conversation without ending it.

        Gates inference structurally: the agent stops receiving context frames
        while recognition, recording and the call timer carry on. Reversible --
        a rolled-back handoff activates the same worker again.
        """
        self.call_monitor.cancel()
        runtime.stop_tool_messages()
        if not runtime.is_child or self._call_worker is None:
            return
        self._agent_on_hold = True
        await self._call_worker.deactivate_worker(runtime.worker.name)

    async def drain_call_pipeline(self, timeout: float = 5.0) -> bool:
        """Wait for everything in flight to reach the caller.

        The flush probe travels through the selected agent's worker and back, so
        this drains the agent's generation stage as well as the call pipeline.
        During hold it stays on the call pipeline and drains queued ring audio.
        """
        if self._call_worker is None:
            return False
        return await self._call_worker.flush_pipeline(timeout=timeout)

    async def pause_background_context_writers(self) -> None:
        """Stop anything that would mutate the conversation behind a handoff."""
        if self._context_summarization_manager:
            await self._context_summarization_manager.cleanup()
        await self._await_pending_extractions()

    def record_transfer_outcome(self, record: dict) -> None:
        """Record how one handoff attempt ended, for the call's run record."""
        self._transfer_outcomes.append(record)
        self._gathered_context["agent_transfers"] = list(self._transfer_outcomes)

    async def handle_agent_error(self, runtime: AgentRuntime, frame) -> None:
        """Decide what one agent's pipeline error means for the call.

        The call pipeline's termination funnel treats a terminal error as the
        end of the call, which is right only for the agent the caller is
        actually talking to. An agent still being prepared, or one already
        handed over, fails its own transfer and leaves the call alone.
        """
        from api.services.pipecat.termination_funnel_processor import (
            is_terminal_error,
        )

        if not is_terminal_error(frame):
            return

        runtime.error = getattr(frame, "error", None) or "pipeline error"
        if runtime is not self._active_agent:
            logger.warning(
                f"Agent visit {runtime.visit_id} is unusable ({runtime.error}); "
                "the call continues with the agent that owns it"
            )
            return

        logger.error(
            f"Agent visit {runtime.visit_id} is unusable ({runtime.error}); "
            "ending the call"
        )
        await self.end_call_with_reason(EndTaskReason.PIPELINE_ERROR.value)

    async def retire_agents(self, reason: str, *, drain: bool = True) -> None:
        """Shut down every agent worker this call created.

        Terminal frames queued on the call worker drain the call pipeline
        only: child propagation runs off a bus message that a frame on the
        push queue never produces. Without this the runner eventually cancels
        the orphans at shutdown, which cuts their final audio and metrics
        instead of draining them.

        Args:
            reason: Recorded as each visit's exit reason.
            drain: Let each agent finish what it is saying. False on the abort
                path, where the caller is already gone or the call is over its
                hard limit and waiting would only delay teardown.
        """
        agents = [
            self.active_agent,
            self.pending_agent,
            *self.__dict__.get("_retired_agents", []),
        ]
        for agent in agents:
            if agent is None or not agent.is_child:
                continue
            agent.exited_at = agent.exited_at or time.time()
            agent.exit_reason = agent.exit_reason or reason
            if drain:
                await agent.retire(reason)
            else:
                await agent.abort(reason)

    def set_audio_config(self, audio_config) -> None:
        """Set the audio configuration for the pipeline."""
        self._audio_config = audio_config

    def set_transport_output(self, transport_output) -> None:
        """Set the transport output processor for direct audio playback.

        Audio queued here bypasses STT and the rest of the pipeline,
        going straight to the caller.
        """
        self._transport_output = transport_output
        self.speech_playback.bind_output(transport_output)
        self._bind_call_monitor(self.active_agent)

    def _conversation_enabled(self) -> bool:
        return self.agent_can_act(self.active_agent) and not self.transfer_in_progress

    def _bind_call_monitor(self, runtime: AgentRuntime) -> None:
        self.speech_playback.observe_responses(runtime.llm)
        self.call_monitor.bind_source(
            runtime.llm, enabled=lambda: self.agent_can_generate(runtime)
        )

    def expect_response(self) -> None:
        """Declare an explicit response request before dispatch to the agent."""
        self.call_monitor.expect_response(self.active_agent.llm)

    def _on_response_timeout(self, source) -> None:
        """Own failure recovery outside the stalled generation worker."""

        async def end_unresponsive_call():
            # An interruption or handoff can win the race with this task.
            if (
                source is not self.active_agent.llm
                or not self.agent_can_generate(self.active_agent)
                or not self.call_monitor.response_timed_out(source)
            ):
                return
            logger.error(
                f"Response watchdog expired for visit {self.active_agent.visit_id}; "
                "ending the call after response audio stopped making progress"
            )
            # Provider retries already had the response budget. Replaying an
            # arbitrary workflow turn could duplicate a tool's side effects.
            await self.end_call_with_reason(
                EndTaskReason.PIPELINE_ERROR.value, abort_immediately=True
            )

        self._response_timeout_task = asyncio.create_task(
            end_unresponsive_call(), name="call-response-timeout"
        )

    def set_fetch_recording_audio(self, fetch_fn) -> None:
        """Set the recording audio fetcher callback."""
        self._fetch_recording_audio = fetch_fn

    def set_mute_pipeline(self, mute: bool) -> None:
        """Set the pipeline mute state.

        This controls whether user input should be muted via the CallbackUserMuteStrategy.
        When muted, the user's audio input will be blocked.

        Args:
            mute: True to mute user input, False to allow input
        """
        logger.debug(f"Setting pipeline mute state to: {mute}")
        self._mute_pipeline = mute

    async def handle_llm_text_frame(self, text: str, visit_id: str | None = None):
        """Accumulate LLM text frames to build reference text.

        The reference text corrects the assistant aggregator's transcript, and
        that aggregator is call-scoped, so text from an agent that no longer
        owns the call is dropped rather than mixed into the running agent's.
        """
        if not self.owns_generation(visit_id):
            return
        self._current_llm_generation_reference_text += text

    def is_call_disposed(self):
        """Check whether a call has been disposed by the engine"""
        return self._call_disposed

    async def get_gathered_context(self) -> dict:
        """Read the call's gathered context.

        A copy, so a caller cannot edit the engine's state by accident: writes
        go through ``record_context`` / ``record_call_tags`` / the disposition
        recorders. Still shallow -- nested values are shared -- so treat the
        result as read-only rather than as an isolated snapshot.
        """
        context = self._gathered_context.copy()
        fallback_metrics = [
            visit["llm_fallback_metrics"]
            for visit in self.agent_visits
            if "llm_fallback_metrics" in visit
        ]
        previous_metrics = context.get("llm_fallback_metrics")
        if isinstance(previous_metrics, dict):
            # Text chat restores completed turns into a fresh engine.
            fallback_metrics.append(previous_metrics)
        if fallback_metrics:
            context["llm_fallback_metrics"] = {
                key: sum(
                    value
                    for metrics in fallback_metrics
                    if isinstance(metrics, dict)
                    and isinstance(value := metrics.get(key, 0), int)
                    and not isinstance(value, bool)
                    and value >= 0
                )
                for key in ("started", "won")
            }
        return context

    async def _open_mcp_sessions(self, agent: AgentRuntime | None = None) -> None:
        """Connect every MCP-category tool referenced by any workflow node.
        Failures degrade (session marked unavailable); never raises."""
        from api.services.workflow.tools.mcp_tool import (
            McpDefinitionError,
            validate_mcp_definition,
        )

        agent = agent or self.active_agent
        try:
            tool_uuids: set[str] = set()
            for node in agent.workflow.nodes.values():
                for tu in getattr(node, "tool_uuids", None) or []:
                    tool_uuids.add(tu)
            if not tool_uuids:
                return

            organization_id = await self._get_organization_id()
            if not organization_id:
                logger.warning("Cannot open MCP sessions: organization_id missing")
                return

            tools = await db_client.get_tools_by_uuids(
                list(tool_uuids), organization_id
            )
            for tool in tools:
                if tool.category != ToolCategory.MCP.value:
                    continue
                try:
                    cfg = validate_mcp_definition(tool.definition)
                except McpDefinitionError as e:
                    logger.warning(
                        f"Skipping MCP tool '{tool.name}' ({tool.tool_uuid}): "
                        f"invalid definition: {e}"
                    )
                    continue

                credential = None
                if cfg["credential_uuid"]:
                    try:
                        credential = await db_client.get_credential_by_uuid(
                            cfg["credential_uuid"], organization_id
                        )
                    except Exception as e:
                        logger.warning(
                            f"MCP tool '{tool.name}': credential fetch failed: {e}"
                        )
                        continue

                session = McpToolSession(
                    tool_uuid=tool.tool_uuid,
                    tool_name=tool.name,
                    url=cfg["url"],
                    credential=credential,
                    tools_filter=cfg["tools_filter"],
                    timeout_secs=cfg["timeout_secs"],
                    sse_read_timeout_secs=cfg["sse_read_timeout_secs"],
                )
                agent.mcp_sessions[tool.tool_uuid] = session
                await session.start_managed()
        except Exception as e:
            logger.opt(exception=True).warning(
                f"Failed to open MCP sessions; call proceeds without MCP tools: {e}",
            )

    def record_tool_result(self, result: dict) -> None:
        """Keep tool outcomes even when no live pipeline can consume their frames."""
        self._gathered_context.setdefault("tool_results", []).append(result)

    async def finish_tool_calls(self) -> None:
        agents = [self.active_agent, self.pending_agent, *self._retired_agents]
        await asyncio.gather(
            *(agent.finish_tool_calls() for agent in agents if agent is not None)
        )

    async def close_mcp_sessions(self) -> None:
        """Release connection owners, including on early call startup failure."""
        for agent in [self.active_agent, self.pending_agent, *self._retired_agents]:
            if agent is not None:
                await agent.close_mcp_sessions()

    async def cleanup(self):
        """Clean up engine resources on disconnect.

        Connection owners are finalized by close_mcp_sessions() in the run
        finally block, including failures before the pipeline starts.
        """
        farewell_task = self._pending_farewell_task
        if farewell_task and farewell_task is not asyncio.current_task():
            farewell_task.cancel()
            try:
                await farewell_task
            except asyncio.CancelledError:
                pass
            finally:
                if self._pending_farewell_task is farewell_task:
                    self._pending_farewell_task = None

        prewarm_tasks = list(self.__dict__.get("_prompt_prewarm_tasks", ()))
        for task in prewarm_tasks:
            task.cancel()
        await asyncio.gather(*prewarm_tasks, return_exceptions=True)
        await self.opening.close()
        await self.cancel_initial_agent_startup()
        for agent in [self.active_agent, self.pending_agent, *self._retired_agents]:
            if agent is not None:
                agent.stop_tool_messages()
        self.speech_playback.cancel_all()
        await self.greeting.flush()
        # Cancel any pending timeout tasks
        if self._response_timeout_task and not self._response_timeout_task.done():
            self._response_timeout_task.cancel()

        # Cancel any in-flight background summarization.
        if self._context_summarization_manager:
            await self._context_summarization_manager.cleanup()
