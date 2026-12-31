import asyncio
from contextlib import asynccontextmanager, suppress
from typing import Optional

from fastapi import HTTPException
from loguru import logger

from api.constants import AGENT_NOT_STARTED_DISPOSITION
from api.db import db_client
from api.enums import WorkflowRunMode
from api.errors.failure import mark_failure_reported
from api.schemas.answer_supervisor import (
    resolve_answer_supervisor_config,
    resolve_listening_window_ms,
)
from api.schemas.workflow_configurations import (
    DEFAULT_MAX_CALL_DURATION_SECONDS,
    DEFAULT_MAX_USER_IDLE_TIMEOUT_SECONDS,
    DEFAULT_SMART_TURN_STOP_SECS,
    DEFAULT_TURN_START_MIN_WORDS,
    DEFAULT_TURN_START_STRATEGY,
    PromptVariablesConfiguration,
    WorkflowConfigurationDefaults,
)
from api.services.call_concurrency import call_concurrency
from api.services.configuration.options.google import GEMINI_LIVE_DUPLEX
from api.services.configuration.registry import (
    REGISTRY,
    ServiceProviders,
    ServiceType,
)
from api.services.enterprise import enterprise
from api.services.integrations import (
    IntegrationRuntimeContext,
    create_runtime_sessions,
)
from api.services.observability import mps_voice
from api.services.observability.active_calls import (
    register_active_call as register_worker_active_call,
)
from api.services.observability.active_calls import (
    unregister_active_call as unregister_worker_active_call,
)
from api.services.pipecat.agent_bridge import AgentBridgeProcessor
from api.services.pipecat.agent_generation_processor import AgentGenerationProcessor
from api.services.pipecat.agent_runtime_factory import (
    AgentGenerationCallbacks,
    AgentRuntimeFactory,
)
from api.services.pipecat.audio_bridge import CallAudioBridge
from api.services.pipecat.audio_config import AudioConfig, create_audio_config
from api.services.pipecat.audio_mixer import organization_ambient_noise_config
from api.services.pipecat.call_opening import OpeningInputGate
from api.services.pipecat.event_handlers import (
    register_audio_data_handler,
    register_event_handlers,
)
from api.services.pipecat.in_memory_buffers import InMemoryLogsBuffer
from api.services.pipecat.pipeline_builder import (
    build_pipeline,
    build_realtime_pipeline,
    create_pipeline_components,
    create_pipeline_task,
)
from api.services.pipecat.pipeline_metrics_aggregator import PipelineMetricsAggregator
from api.services.pipecat.pre_call_fetch import execute_pre_call_fetch_result
from api.services.pipecat.processors.answer_supervisor import AnswerSupervisor
from api.services.pipecat.realtime_feedback_events import (
    build_node_transition_event,
)
from api.services.pipecat.realtime_feedback_observer import (
    RealtimeFeedbackObserver,
    register_turn_log_handlers,
)
from api.services.pipecat.recording_audio_cache import (
    create_recording_audio_fetcher,
    warm_recording_cache,
)
from api.services.pipecat.service_factory import (
    create_llm_service,
    create_llm_service_from_provider,
    create_realtime_llm_service,
    create_stt_service,
    get_llm_runtime_configuration,
    stt_uses_external_turns,
)
from api.services.pipecat.termination_funnel_processor import (
    TerminationFunnelProcessor,
)
from api.services.pipecat.tracing_config import (
    ensure_tracing,
)
from api.services.pipecat.transcript_log_coordinator import TranscriptLogCoordinator
from api.services.pipecat.transport_setup import create_webrtc_transport
from api.services.pipecat.worker_runner import (
    create_worker_runner,
    run_worker_runner,
)
from api.services.pipecat.ws_sender_registry import get_ws_sender
from api.services.telephony import registry as telephony_registry
from api.services.workflow.answer_classification_service import (
    AnswerClassificationService,
)
from api.services.workflow.dto import ReactFlowDTO
from api.services.workflow.initial_context import (
    merge_external_initial_context,
    run_template_context,
)
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow.share_links import cap_call_seconds
from api.services.workflow.workflow_graph import WorkflowGraph
from api.services.workflow_run_failure import mark_workflow_run_failed
from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.turns.user_mute import (
    CallbackUserMuteStrategy,
    FunctionCallUserMuteStrategy,
)
from pipecat.turns.user_start import (
    ExternalUserTurnStartStrategy,
    MinWordsUserTurnStartStrategy,
)
from pipecat.turns.user_start.transcription_user_turn_start_strategy import (
    TranscriptionUserTurnStartStrategy,
)
from pipecat.turns.user_start.vad_user_turn_start_strategy import (
    VADUserTurnStartStrategy,
)
from pipecat.turns.user_stop import (
    ExternalUserTurnStopStrategy,
    SpeechTimeoutUserTurnStopStrategy,
    TurnAnalyzerUserTurnStopStrategy,
)
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.utils.enums import RealtimeFeedbackType
from pipecat.utils.run_context import set_current_org_id, set_current_run_id

# Setup tracing if enabled
ensure_tracing()

DEFAULT_USER_TURN_STOP_TIMEOUT = 5.0
EXTERNAL_TURN_USER_STOP_TIMEOUT = 30.0


def _default_llm_model(provider: str) -> str:
    """The provider's own default model, for configurations that saved none."""
    config_cls = REGISTRY[ServiceType.LLM].get(provider)
    # The service factory rejects unknown providers with a clear error.
    return config_cls.model_fields["model"].default if config_cls else ""


def _create_answer_supervisor(
    voicemail_config,
    *,
    is_realtime,
    start_node,
    context,
    user_config,
    correlation_id,
    get_parent_context=None,
):
    config = resolve_answer_supervisor_config(
        voicemail_config,
        is_realtime=is_realtime,
        start_node=start_node,
    )
    if config is None:
        return None
    if not config.enabled:
        return AnswerSupervisor(config, context=context)
    # Private inference uses its own service and fixed subtype instructions.
    if voicemail_config.get("use_workflow_llm", True):
        classifier_llm = create_llm_service(
            user_config,
            correlation_id=correlation_id,
            usage_context="voicemail_detection",
        )
    else:
        provider = voicemail_config.get("provider", "openai")
        classifier_llm = create_llm_service_from_provider(
            provider=provider,
            model=voicemail_config.get("model") or _default_llm_model(provider),
            api_key=voicemail_config.get("api_key", ""),
            usage_context="voicemail_detection",
        )
    classifier = AnswerClassificationService(
        classifier_llm,
        system_prompt=voicemail_config.get("system_prompt"),
        get_parent_context=get_parent_context,
    )
    return AnswerSupervisor(config, context=context, classify=classifier.classify)


def _create_opening_input_gate(start_node, audio_buffer):
    # The downstream aggregator cannot detect speech while this gate retains
    # realtime audio. Cascade calls keep aggregation live behind an inference gate.
    window_ms = resolve_listening_window_ms(start_node)
    return OpeningInputGate(
        capture_audio=audio_buffer.capture_opening_audio,
        vad=SileroVADAnalyzer(params=VADParams(stop_secs=0.2))
        if window_ms > 0
        else None,
    )


def _create_user_mute_strategies(engine, answer_supervisor):
    strategies = [
        FunctionCallUserMuteStrategy(),
        CallbackUserMuteStrategy(should_mute_callback=engine.should_mute_user),
    ]
    return strategies


def _resolve_user_turn_stop_timeout(
    run_configs: dict, *, uses_external_turns: bool
) -> float:
    if "user_turn_stop_timeout" in run_configs:
        return float(run_configs["user_turn_stop_timeout"])
    if uses_external_turns:
        return EXTERNAL_TURN_USER_STOP_TIMEOUT
    return DEFAULT_USER_TURN_STOP_TIMEOUT


def _resolve_turn_start_min_words(run_configs: dict) -> int:
    min_words = run_configs.get("turn_start_min_words")
    return max(
        1,
        int(DEFAULT_TURN_START_MIN_WORDS if min_words is None else min_words),
    )


def _create_non_realtime_user_turn_start_strategies(
    run_configs: dict, *, uses_external_turns: bool
):
    """Return user turn start strategies for non-realtime pipelines."""

    turn_start_strategy = run_configs.get(
        "turn_start_strategy", DEFAULT_TURN_START_STRATEGY
    )
    if turn_start_strategy not in ("default", "min_words"):
        turn_start_strategy = DEFAULT_TURN_START_STRATEGY

    if turn_start_strategy == "min_words":
        return [
            MinWordsUserTurnStartStrategy(
                min_words=_resolve_turn_start_min_words(run_configs)
            )
        ]

    # Voice activity mode follows provider turn starts when available. Keep local VAD
    # out of that path so it cannot interrupt before the provider confirms speech.
    if uses_external_turns:
        return [ExternalUserTurnStartStrategy(enable_interruptions=True)]

    return [TranscriptionUserTurnStartStrategy(), VADUserTurnStartStrategy()]


def _create_non_realtime_user_turn_stop_strategies(
    run_configs: dict, *, uses_external_turns: bool
):
    """Return user turn stop strategies for non-realtime pipelines."""

    if uses_external_turns:
        return [ExternalUserTurnStopStrategy()]

    if run_configs.get("turn_stop_strategy") == "turn_analyzer":
        smart_turn_params = SmartTurnParams(
            stop_secs=run_configs.get(
                "smart_turn_stop_secs", DEFAULT_SMART_TURN_STOP_SECS
            )
        )
        return [
            TurnAnalyzerUserTurnStopStrategy(
                turn_analyzer=LocalSmartTurnAnalyzerV3(params=smart_turn_params)
            )
        ]

    return [SpeechTimeoutUserTurnStopStrategy()]


def _create_realtime_user_turn_config(provider: str, model: str | None = None):
    """Return user turn strategies and optional local VAD for realtime providers."""

    if (
        provider == ServiceProviders.OPENAI_REALTIME.value and model == "gpt-live-1"
    ) or (
        provider == ServiceProviders.GOOGLE_REALTIME.value
        and (model or "").removeprefix("models/") == GEMINI_LIVE_DUPLEX
    ):
        # Live keeps listening while speaking and handles barge-in itself.
        return (
            UserTurnStrategies(
                start=[ExternalUserTurnStartStrategy(enable_interruptions=False)],
                stop=[ExternalUserTurnStopStrategy(wait_for_transcript=False)],
            ),
            None,
        )

    def external_provider_turn_config():
        # Since pipecat 1.8 these services propose turn boundaries
        # (Proposed*SpeakingFrame) instead of announcing them, and no longer
        # broadcast the barge-in themselves — the start strategy resolving the
        # proposal owns it. Interruptions must therefore be enabled here, or
        # nothing in the pipeline would broadcast them.
        return (
            UserTurnStrategies(
                start=[ExternalUserTurnStartStrategy(enable_interruptions=True)],
                stop=[ExternalUserTurnStopStrategy(wait_for_transcript=False)],
            ),
            None,
        )

    def local_vad_turn_config(*, enable_interruptions: bool):
        return (
            UserTurnStrategies(
                start=[
                    VADUserTurnStartStrategy(enable_interruptions=enable_interruptions)
                ],
                stop=[SpeechTimeoutUserTurnStopStrategy(wait_for_transcript=False)],
            ),
            SileroVADAnalyzer(params=VADParams(stop_secs=0.2)),
        )

    if provider in {
        ServiceProviders.GOOGLE_REALTIME.value,
        ServiceProviders.GOOGLE_VERTEX_REALTIME.value,
        ServiceProviders.AWS_NOVA_SONIC.value,
    }:
        # Let the provider own barge-in via its server-side VAD, but keep local
        # Silero VAD for early user-turn start and speaking-state tracking.
        return local_vad_turn_config(enable_interruptions=False)

    if provider in {
        ServiceProviders.OPENAI_REALTIME.value,
        ServiceProviders.AZURE_REALTIME.value,
    }:
        # OpenAI-compatible Realtime services already emit speaking-state frames
        # and interruption events from the provider, so the aggregator should
        # follow those external signals rather than run its own local VAD.
        return external_provider_turn_config()
    if provider == ServiceProviders.GROK_REALTIME.value:
        # Grok Voice Agent emits server-side speech-start/stop and
        # interruption signals, so local VAD should stay out of the way.
        return external_provider_turn_config()
    if provider == ServiceProviders.ULTRAVOX_REALTIME.value:
        # Ultravox does not emit user-turn frames, so local VAD supplies
        # lifecycle signals for Dograh observers/controllers.
        return local_vad_turn_config(enable_interruptions=True)

    return local_vad_turn_config(enable_interruptions=True)


async def _renew_voice_deadline(run_id: int, organization_id: int) -> None:
    # Normal short calls complete before the first write. The deadline also
    # covers setup and drain time beyond the configured call duration.
    while True:
        await asyncio.sleep(600)
        try:
            await db_client.renew_voice_deadline(run_id, organization_id)
        except Exception:
            logger.exception(f"Could not renew voice deadline for run {run_id}")


@asynccontextmanager
async def _guard_voice_pipeline(run_id: int, organization_id: int, claimed: bool):
    """Only the worker that won the start claim can report a setup failure."""
    if not claimed:
        yield
        return

    heartbeat = asyncio.create_task(_renew_voice_deadline(run_id, organization_id))
    try:
        yield
    except (Exception, asyncio.CancelledError):
        # on_pipeline_finished may already have committed a real outcome.
        await mark_workflow_run_failed(
            run_id,
            "Voice pipeline stopped before completion",
            organization_id=organization_id,
            only_if_unfinished=True,
        )
        raise
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat


async def run_pipeline_telephony(
    websocket,
    *,
    provider_name: str,
    workflow_id: int,
    workflow_run_id: int,
    organization_id: int,
    call_id: str,
    transport_kwargs: dict,
) -> None:
    """Run a pipeline for any telephony provider."""
    # Register before any async setup so deploy drains see calls that are still
    # resolving DB/config/transport state.
    register_worker_active_call(workflow_run_id)
    try:
        await _run_pipeline_telephony_impl(
            websocket,
            provider_name=provider_name,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            call_id=call_id,
            transport_kwargs=transport_kwargs,
        )
    finally:
        try:
            await call_concurrency.unregister_active_call(workflow_run_id)
        finally:
            unregister_worker_active_call(workflow_run_id)


async def _run_pipeline_telephony_impl(
    websocket,
    *,
    provider_name: str,
    workflow_id: int,
    workflow_run_id: int,
    organization_id: int,
    call_id: str,
    transport_kwargs: dict,
) -> None:
    """Run a pipeline for any telephony provider.

    Replaces the previous per-provider run_pipeline_<x> functions. The
    provider's transport factory and audio config are looked up from the
    registry, so adding a new provider requires no changes here.

    Args:
        websocket: The accepted WebSocket from the provider.
        provider_name: Stable identifier of the provider (registry key).
        workflow_id: Workflow being executed.
        workflow_run_id: Workflow run row.
        organization_id: Tenant owning the workflow and the run. Every lookup
            below is scoped by it; the workflow owner is read off the workflow
            row and used only for attribution.
        call_id: Provider call identifier.
        transport_kwargs: Provider-specific kwargs forwarded to the transport
            factory (e.g. stream_sid + call_sid for Twilio).
    """
    logger.debug(f"Running {provider_name} pipeline for workflow_run {workflow_run_id}")
    set_current_run_id(workflow_run_id)

    workflow = await db_client.get_workflow(
        workflow_id, organization_id=organization_id
    )
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")
    set_current_org_id(workflow.organization_id)

    ambient_noise_config = None
    if workflow.workflow_configurations:
        ambient_noise_config = organization_ambient_noise_config(
            workflow.workflow_configurations.get("ambient_noise_configuration"),
            workflow.organization_id,
        )

    # The telephony config id is stamped on the workflow run when it's created
    # (test call, campaign dispatch, inbound). Transports use it to load creds
    # from the right config row. Falls back to None for legacy runs (transports
    # then resolve the org's default config).
    workflow_run = await db_client.get_workflow_run(
        workflow_run_id, organization_id=organization_id
    )
    if not workflow_run:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if workflow_run.workflow_id != workflow_id:
        raise HTTPException(status_code=400, detail="workflow_run_workflow_mismatch")

    # Some carriers connect while ringing. Claim only when media starts.
    # Recheck after a lost claim: a callback may already have closed the run.
    claimed = await db_client.mark_workflow_run_running(
        workflow_run_id, organization_id
    )
    if claimed:
        logger.info(
            f"[run {workflow_run_id}] Set workflow run state to 'running' for {provider_name} provider"
        )
    else:
        try:
            current_run = await db_client.get_workflow_run(
                workflow_run_id, organization_id=organization_id
            )
        except Exception as e:
            # Not knowing why the claim was lost is no reason to drop a live
            # call: fall back to starting the pipeline.
            logger.error(
                f"[run {workflow_run_id}] Could not re-read the run after a "
                f"lost claim; starting the pipeline: {e}"
            )
            current_run = workflow_run
        current_context = getattr(current_run, "gathered_context", None) or {}
        completion = (getattr(current_run, "extra", None) or {}).get(
            "workflow_completion"
        ) or {}
        if (
            getattr(current_run, "is_completed", False)
            or current_context.get("call_disposition") == AGENT_NOT_STARTED_DISPOSITION
            or completion.get("integrations_only") is True
        ):
            logger.info(
                f"[run {workflow_run_id}] Late media after terminal notification, skipping pipeline"
            )
            return
        logger.info(
            f"[run {workflow_run_id}] Run was no longer 'initialized' at stream "
            f"start (state={getattr(current_run, 'state', None)}); starting the "
            f"pipeline anyway"
        )

    async with _guard_voice_pipeline(workflow_run_id, organization_id, claimed):
        telephony_configuration_id = None
        if workflow_run.initial_context:
            telephony_configuration_id = workflow_run.initial_context.get(
                "telephony_configuration_id"
            )

        # Resolve effective org config here so the transport can tune its
        # bot-stopped-speaking fallback based on is_realtime; pass the resolved
        # values into _run_pipeline so it doesn't fetch them again.
        from api.services.configuration.run_model_configuration import (
            get_effective_ai_model_configuration_for_run,
        )

        run_configs = workflow_run.definition.workflow_configurations or {}
        user_config = await get_effective_ai_model_configuration_for_run(
            organization_id=workflow.organization_id,
            workflow_configurations=run_configs,
            workflow_run=workflow_run,
        )
        is_realtime = bool(user_config.is_realtime and user_config.realtime is not None)

        spec = telephony_registry.get(provider_name)
        audio_config = create_audio_config(provider_name)

        transport = await spec.transport_factory(
            websocket,
            workflow_run_id,
            audio_config,
            workflow.organization_id,
            ambient_noise_config=ambient_noise_config,
            telephony_configuration_id=telephony_configuration_id,
            is_realtime=is_realtime,
            **transport_kwargs,
        )

        try:
            await _run_pipeline_impl(
                transport,
                workflow_id,
                workflow_run_id,
                # Attribution only — scoping is driven by organization_id below.
                workflow.user_id,
                audio_config=audio_config,
                workflow_run=workflow_run,
                resolved_user_config=user_config,
                organization_id=organization_id,
                provider_call_id=call_id,
            )
        except Exception as e:
            # Closest layer to the failure and the only one with the traceback, so
            # it owns the report; outer handlers see the mark and stay quiet.
            logger.opt(exception=True).error(
                f"[run {workflow_run_id}] Error in {provider_name} pipeline: {e}",
            )
            mark_failure_reported(e)
            raise


async def run_pipeline_smallwebrtc(
    webrtc_connection: SmallWebRTCConnection,
    workflow_id: int,
    workflow_run_id: int,
    user_id: int,
    call_context_vars: dict = {},
    user_provider_id: str | None = None,
    organization_id: int | None = None,
) -> None:
    """Run pipeline for WebRTC connections."""
    # Register before any async setup so deploy drains see calls that are still
    # resolving DB/config/transport state.
    register_worker_active_call(workflow_run_id)
    try:
        await _run_pipeline_smallwebrtc_impl(
            webrtc_connection,
            workflow_id,
            workflow_run_id,
            user_id,
            call_context_vars=call_context_vars,
            user_provider_id=user_provider_id,
            organization_id=organization_id,
        )
    finally:
        try:
            await call_concurrency.unregister_active_call(workflow_run_id)
        finally:
            unregister_worker_active_call(workflow_run_id)


async def _run_pipeline_smallwebrtc_impl(
    webrtc_connection: SmallWebRTCConnection,
    workflow_id: int,
    workflow_run_id: int,
    user_id: int,
    call_context_vars: dict = {},
    user_provider_id: str | None = None,
    organization_id: int | None = None,
) -> None:
    """Run pipeline for WebRTC connections"""
    logger.debug(
        f"Running pipeline for WebRTC connection with workflow_id: {workflow_id} and workflow_run_id: {workflow_run_id}"
    )
    set_current_run_id(workflow_run_id)

    workflow_scope = (
        {"organization_id": organization_id}
        if organization_id is not None
        else {"user_id": user_id}
    )

    # Get workflow to extract all pipeline configurations.
    workflow = await db_client.get_workflow(workflow_id, **workflow_scope)

    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")
    # Set org context early so tasks created by the transport inherit it
    set_current_org_id(workflow.organization_id)

    ambient_noise_config = None
    if workflow.workflow_configurations:
        if "ambient_noise_configuration" in workflow.workflow_configurations:
            ambient_noise_config = organization_ambient_noise_config(
                workflow.workflow_configurations["ambient_noise_configuration"],
                workflow.organization_id,
            )

    # Create audio configuration for WebRTC
    audio_config = create_audio_config(WorkflowRunMode.SMALLWEBRTC.value)

    # Resolve workflow_run + effective org config here so the transport can
    # tune its bot-stopped-speaking fallback based on is_realtime. _run_pipeline
    # reuses these via kwargs so we don't fetch twice.
    from api.services.configuration.run_model_configuration import (
        get_effective_ai_model_configuration_for_run,
    )

    workflow_run = await db_client.get_workflow_run(workflow_run_id, **workflow_scope)
    if not workflow_run:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if workflow_run.workflow_id != workflow_id:
        raise HTTPException(
            status_code=400,
            detail="workflow_run_workflow_mismatch",
        )

    # Compete with expiration under the same lock. An already claimed or
    # expired browser run cannot start a second session.
    if not await db_client.mark_workflow_run_running(
        workflow_run_id, workflow.organization_id
    ):
        raise HTTPException(
            status_code=409, detail="Workflow run is no longer available"
        )
    async with _guard_voice_pipeline(workflow_run_id, workflow.organization_id, True):
        run_configs = workflow_run.definition.workflow_configurations or {}
        user_config = await get_effective_ai_model_configuration_for_run(
            organization_id=workflow.organization_id,
            workflow_configurations=run_configs,
            workflow_run=workflow_run,
        )
        is_realtime = bool(user_config.is_realtime and user_config.realtime is not None)

        transport = await create_webrtc_transport(
            webrtc_connection,
            workflow_run_id,
            audio_config,
            ambient_noise_config,
            is_realtime=is_realtime,
        )
        await _run_pipeline_impl(
            transport,
            workflow_id,
            workflow_run_id,
            user_id,
            call_context_vars=call_context_vars,
            audio_config=audio_config,
            user_provider_id=user_provider_id,
            workflow_run=workflow_run,
            resolved_user_config=user_config,
            organization_id=organization_id,
        )


async def _run_pipeline(
    transport,
    workflow_id: int,
    workflow_run_id: int,
    user_id: int,
    call_context_vars: dict = {},
    audio_config: AudioConfig = None,
    user_provider_id: str | None = None,
    workflow_run=None,
    resolved_user_config=None,
    organization_id: int | None = None,
) -> None:
    """Run the pipeline with active-call drain accounting."""
    register_worker_active_call(workflow_run_id)
    try:
        await _run_pipeline_impl(
            transport,
            workflow_id,
            workflow_run_id,
            user_id,
            call_context_vars=call_context_vars,
            audio_config=audio_config,
            user_provider_id=user_provider_id,
            workflow_run=workflow_run,
            resolved_user_config=resolved_user_config,
            organization_id=organization_id,
        )
    finally:
        try:
            await call_concurrency.unregister_active_call(workflow_run_id)
        finally:
            unregister_worker_active_call(workflow_run_id)


async def _run_pipeline_impl(
    transport,
    workflow_id: int,
    workflow_run_id: int,
    user_id: int,
    call_context_vars: dict = {},
    audio_config: AudioConfig = None,
    user_provider_id: str | None = None,
    workflow_run=None,
    resolved_user_config=None,
    organization_id: int | None = None,
    provider_call_id: str | None = None,
) -> None:
    """
    Run the pipeline with the given transport and configuration

    Args:
        transport: The transport to use for the pipeline
        workflow_id: The ID of the workflow
        workflow_run_id: The ID of the workflow run
        user_id: The ID of the user
        workflow_run: Pre-fetched workflow run row. Fetched here if None.
        resolved_user_config: Organization model configuration with workflow
            model_overrides already applied. Fetched and resolved here if None.
    """
    workflow_scope = (
        {"organization_id": organization_id}
        if organization_id is not None
        else {"user_id": user_id}
    )

    if workflow_run is None:
        workflow_run = await db_client.get_workflow_run(
            workflow_run_id, **workflow_scope
        )
    if not workflow_run:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if workflow_run.workflow_id != workflow_id:
        raise HTTPException(
            status_code=400,
            detail="workflow_run_workflow_mismatch",
        )

    # If the workflow run is already completed, we don't need to run it again
    if workflow_run.is_completed:
        raise HTTPException(status_code=400, detail="Workflow run already completed")

    # The start request's variables win over what the run was created with;
    # the pre-call fetch, applied once the caller is connected, wins over both.
    merged_call_context_vars = run_template_context(workflow_run)
    merged_call_context_vars.update(
        merge_external_initial_context({}, call_context_vars)
    )

    # Use the actual run ID even if persisted context contains a stale value.
    merged_call_context_vars["workflow_run_id"] = workflow_run_id

    # Only telephony passes an authenticated provider call identifier. Make it
    # available to workflow prompts and tools, overriding any stale or
    # externally supplied value persisted on the workflow run.
    if provider_call_id is not None:
        merged_call_context_vars["call_id"] = provider_call_id

    # Get workflow for metadata (name, organization_id, call_disposition_codes)
    workflow = await db_client.get_workflow(workflow_id, **workflow_scope)
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")

    # Use the run's pinned definition for graph + configs (not the workflow's current)
    run_definition = workflow_run.definition
    run_workflow_json = run_definition.workflow_json
    run_configs = run_definition.workflow_configurations or {}

    # Extract configurations from the version's workflow_configurations
    max_call_duration_seconds = DEFAULT_MAX_CALL_DURATION_SECONDS
    max_user_idle_timeout = DEFAULT_MAX_USER_IDLE_TIMEOUT_SECONDS
    keyterms = None  # Dictionary words for STT boosting
    transcript_config = run_configs.get("transcript_configuration") or {}
    include_transcript_end_timestamps = bool(
        transcript_config.get("include_end_timestamps", False)
    )

    if run_configs:
        if "max_call_duration" in run_configs:
            max_call_duration_seconds = run_configs["max_call_duration"]

        if "max_user_idle_timeout" in run_configs:
            max_user_idle_timeout = run_configs["max_user_idle_timeout"]

        if "dictionary" in run_configs:
            dictionary = run_configs["dictionary"]
            if dictionary and isinstance(dictionary, str):
                keyterms = [
                    term.strip() for term in dictionary.split(",") if term.strip()
                ]

    # Resolve model overrides from the version onto global org config (skip
    # when the caller already resolved it).
    if resolved_user_config is None:
        from api.services.configuration.run_model_configuration import (
            get_effective_ai_model_configuration_for_run,
        )

        user_config = await get_effective_ai_model_configuration_for_run(
            organization_id=workflow.organization_id,
            workflow_configurations=run_configs,
            workflow_run=workflow_run,
        )
    else:
        user_config = resolved_user_config

    workflow_graph = WorkflowGraph(
        ReactFlowDTO.model_validate(run_workflow_json),
        skip_instance_constraints_for={"trigger"},
    )
    call_dispositions = WorkflowConfigurationDefaults.model_validate(
        {"call_dispositions": run_configs.get("call_dispositions") or []}
    ).call_dispositions
    needs_extraction_llm = workflow_graph.uses_variable_extraction() or bool(
        call_dispositions
    )

    # Pre-call fetch: started before anything else is built so it overlaps the
    # rest of setup. The caller hears a ringer if it is still pending once the
    # pipeline is up, and the first agent is built from its result.
    pre_call_fetch_task = None
    start_node = workflow_graph.nodes.get(workflow_graph.start_node_id)
    call_direction = getattr(workflow_run, "call_type", None)
    if hasattr(call_direction, "value"):
        call_direction = call_direction.value
    call_direction = call_direction or merged_call_context_vars.get("direction")
    if (
        start_node
        and start_node.should_run_pre_call_fetch(call_direction)
        and start_node.pre_call_fetch_url
    ):
        logger.info(
            f"Pre-call fetch enabled for {call_direction or 'unknown'} workflow "
            f"run {workflow_run_id}, "
            f"firing request to {start_node.pre_call_fetch_url}"
        )
        pre_call_fetch_task = asyncio.create_task(
            execute_pre_call_fetch_result(
                url=start_node.pre_call_fetch_url,
                method=start_node.pre_call_fetch_method,
                custom_headers=start_node.pre_call_fetch_headers,
                body_template=start_node.pre_call_fetch_body,
                credential_uuid=start_node.pre_call_fetch_credential_uuid,
                call_context_vars=merged_call_context_vars,
                workflow_id=workflow_id,
                workflow_run_id=workflow_run_id,
                organization_id=workflow.organization_id,
            )
        )

    from api.services.managed_model_services import (
        MPS_CORRELATION_ID_CONTEXT_KEY,
        ensure_mps_correlation_id,
    )

    mps_correlation_id = await ensure_mps_correlation_id(
        ai_model_config=user_config,
        workflow_run_id=workflow_run_id,
        initial_context=merged_call_context_vars,
    )
    if mps_correlation_id:
        merged_call_context_vars[MPS_CORRELATION_ID_CONTEXT_KEY] = mps_correlation_id

    # Detect realtime mode (speech-to-speech services like OpenAI Realtime, Gemini Live)
    is_realtime = user_config.is_realtime and user_config.realtime is not None

    # Only call-scoped services are built here. A cascade call's first agent
    # (its LLM and TTS) is a visit-scoped stage, built once the pre-call fetch
    # has settled in `PipecatEngine.finalize_initial_agent`, so the fetch can
    # still choose those models. A realtime call's one service is call-owned.
    if is_realtime:
        llm = create_realtime_llm_service(user_config, audio_config)
        stt = None
        # Realtime services don't implement run_inference, so create a
        # separate text LLM for variable extraction and other out-of-band
        # inference calls.
        inference_llm = create_llm_service(
            user_config,
            correlation_id=mps_correlation_id,
        )
        # Extraction gets a separately tagged client only where it would be
        # billed separately from the conversation.
        variable_extraction_llm = (
            create_llm_service(
                user_config,
                correlation_id=mps_correlation_id,
                usage_context="variable_extraction",
            )
            if needs_extraction_llm
            and user_config.llm.provider == ServiceProviders.DOGRAH.value
            else inference_llm
        )
        # llm_* refers to the side-channel text LLM (variable extraction,
        # voicemail detection); realtime_* is the speech-to-speech service.
        runtime_configuration = {
            "realtime_provider": user_config.realtime.provider,
            "realtime_model": user_config.realtime.model,
            **get_llm_runtime_configuration(user_config),
        }
    else:
        stt = create_stt_service(
            user_config,
            audio_config,
            keyterms=keyterms,
            correlation_id=mps_correlation_id,
        )
        llm = None
        inference_llm = None
        variable_extraction_llm = None
        runtime_configuration = None

    await db_client.update_workflow_run(
        workflow_run_id, initial_context=merged_call_context_vars
    )

    # Create in-memory logs buffer early so it can be used by engine callbacks
    in_memory_logs_buffer = InMemoryLogsBuffer(workflow_run_id)

    # Create node transition callback (always logs to buffer, optionally streams to WS)
    ws_sender = get_ws_sender(workflow_run_id)

    async def send_node_transition(
        node_id: str,
        node_name: str,
        previous_node_id: Optional[str],
        previous_node_name: Optional[str],
        allow_interrupt: bool = False,
    ) -> None:
        """Send node transition event to logs buffer and optionally via WebSocket."""
        # Update current node on the buffer so subsequent events are tagged
        in_memory_logs_buffer.set_current_node(node_id, node_name)

        message = build_node_transition_event(
            node_id=node_id,
            node_name=node_name,
            previous_node_id=previous_node_id,
            previous_node_name=previous_node_name,
            allow_interrupt=allow_interrupt,
        )
        # Send via WebSocket if available
        if ws_sender:
            try:
                await ws_sender({**message, "node_id": node_id, "node_name": node_name})
            except Exception as e:
                logger.debug(f"Failed to send node transition via WebSocket: {e}")

        # Always log to in-memory buffer (node_id/node_name injected by buffer's append)
        try:
            await in_memory_logs_buffer.append(message)
        except Exception as e:
            logger.error(f"Failed to append node transition to logs buffer: {e}")

    node_transition_callback = send_node_transition

    # Extract embeddings configuration from user config
    embeddings_api_key = None
    embeddings_model = None
    embeddings_base_url = None
    embeddings_provider = None
    embeddings_endpoint = None
    embeddings_api_version = None
    if user_config and user_config.embeddings:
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

    # Check organization-level recording availability. Node preparation enables
    # recording instructions and routing only for prompts that reference them.
    has_recordings = await db_client.has_active_recordings(workflow.organization_id)

    context_compaction_enabled = (workflow.workflow_configurations or {}).get(
        "context_compaction_enabled", False
    )
    # Context compaction doesn't apply in realtime mode: the speech-to-speech
    # service manages its own conversation state server-side.
    if is_realtime and context_compaction_enabled:
        logger.info("Disabling context_compaction_enabled for realtime workflow run")
        context_compaction_enabled = False

    voice_tracker = mps_voice.VoiceTracker(user_config, mps_correlation_id)
    engine = PipecatEngine(
        on_agent_configured=voice_tracker.update,
        llm=llm,
        inference_llm=inference_llm,
        variable_extraction_llm=variable_extraction_llm,
        workflow=workflow_graph,
        call_context_vars=merged_call_context_vars,
        workflow_run_id=workflow_run_id,
        node_transition_callback=node_transition_callback,
        embeddings_api_key=embeddings_api_key,
        embeddings_model=embeddings_model,
        embeddings_base_url=embeddings_base_url,
        embeddings_provider=embeddings_provider,
        embeddings_endpoint=embeddings_endpoint,
        embeddings_api_version=embeddings_api_version,
        has_recordings=has_recordings,
        is_realtime=is_realtime,
        context_compaction_enabled=context_compaction_enabled,
        prompt_variables=PromptVariablesConfiguration.model_validate(
            run_configs.get("prompt_variables") or {}
        ),
        call_dispositions=call_dispositions,
        # Voice calls hand final extraction to the completion worker after hangup.
        defer_final_extraction=True,
    )

    # Create pipeline components
    audio_buffer, context = create_pipeline_components(audio_config)

    integration_runtime_sessions = create_runtime_sessions(
        IntegrationRuntimeContext(
            workflow_run_id=workflow_run_id,
            organization_id=workflow.organization_id,
            workflow_run=workflow_run,
            workflow_graph=workflow_graph,
            run_definition=run_definition,
            user_config=user_config,
            is_realtime=is_realtime,
            context_messages_provider=lambda: context.messages,
        )
    )

    # Set the context, audio_config, and audio_buffer after creation
    engine.set_context(context)
    engine.set_audio_config(audio_config)

    assistant_params = LLMAssistantAggregatorParams(
        correct_aggregation_callback=engine.create_aggregation_correction_callback(),
    )

    voicemail_config = run_configs.get("voicemail_detection", {})
    answer_supervisor = _create_answer_supervisor(
        voicemail_config,
        is_realtime=is_realtime,
        start_node=start_node,
        context=context,
        user_config=user_config,
        correlation_id=mps_correlation_id,
        get_parent_context=engine._get_otel_context,
    )
    user_mute_strategies = _create_user_mute_strategies(engine, answer_supervisor)
    if answer_supervisor is None:
        engine.opening.input_gate = _create_opening_input_gate(start_node, audio_buffer)
    user_vad_analyzer = SileroVADAnalyzer(params=VADParams(stop_secs=0.2))

    # Configure turn strategies based on STT provider, model, and workflow configuration
    if is_realtime:
        uses_external_turns = False
        # Realtime services still need user-turn tracking even when the model
        # itself owns speech generation and interruption behavior.
        user_turn_strategies, user_vad_analyzer = _create_realtime_user_turn_config(
            user_config.realtime.provider, user_config.realtime.model
        )
    else:
        # Provider turn endings stay authoritative even when a word threshold
        # controls when the caller can interrupt.
        uses_external_turns = stt_uses_external_turns(user_config)
        user_turn_start_strategies = _create_non_realtime_user_turn_start_strategies(
            run_configs,
            uses_external_turns=uses_external_turns,
        )
        turn_start_strategy = run_configs.get(
            "turn_start_strategy", DEFAULT_TURN_START_STRATEGY
        )
        # Log the configured choice alongside the concrete strategies it selects.
        logger.info(
            f"[run {workflow_run_id}] Non-realtime interrupt strategy "
            f"requested={turn_start_strategy} "
            f"resolved={','.join(type(s).__name__ for s in user_turn_start_strategies)} "
            f"uses_external_turns={uses_external_turns}"
        )

        user_turn_stop_strategies = _create_non_realtime_user_turn_stop_strategies(
            run_configs,
            uses_external_turns=uses_external_turns,
        )
        user_turn_strategies = UserTurnStrategies(
            start=user_turn_start_strategies,
            stop=user_turn_stop_strategies,
        )

    user_turn_stop_timeout = _resolve_user_turn_stop_timeout(
        run_configs,
        uses_external_turns=uses_external_turns,
    )

    user_params = LLMUserAggregatorParams(
        user_turn_strategies=user_turn_strategies,
        should_interrupt=engine.should_interrupt_user_turn,
        user_mute_strategies=user_mute_strategies,
        user_turn_stop_timeout=user_turn_stop_timeout,
        # The call monitor owns idle reminders and response deadlines together.
        user_idle_timeout=0,
        vad_analyzer=user_vad_analyzer,
    )
    if is_realtime:
        context_aggregator = LLMContextAggregatorPair(
            context,
            assistant_params=assistant_params,
            user_params=user_params,
            # Live publishes final user transcripts before delegation starts.
            realtime_service_mode=not (
                user_config.realtime.provider == ServiceProviders.OPENAI_REALTIME.value
                and user_config.realtime.model == "gpt-live-1"
            ),
        )
        user_context_aggregator, assistant_context_aggregator = context_aggregator
    else:
        user_context_aggregator, assistant_context_aggregator = (
            LLMContextAggregatorPair(
                context,
                user_params=user_params,
                assistant_params=assistant_params,
                realtime_service_mode=False,
            )
        )
        engine.greeting.bind(user_context_aggregator)

    # Every cascade call runs the split pipeline: everything call-scoped stays
    # here and the generation stage (LLM through TTS) runs in a worker per
    # agent visit, so replacing the agent never touches the transport, the
    # recording or the conversation. A realtime call has no such stage to lift
    # out -- the one speech-to-speech service consumes the caller's audio
    # directly -- so it keeps its own single-worker shape and cannot transfer.
    worker_runner = create_worker_runner()
    call_worker_name = f"call-{workflow_run_id}"

    # One call monitor owns user-idle, response and duration limits in both shapes.
    call_monitor_processor = engine.call_monitor
    call_monitor_processor.max_call_duration_seconds = cap_call_seconds(
        max_call_duration_seconds, workflow_run.annotations
    )
    call_monitor_processor.bind_user(
        user_context_aggregator, idle_timeout=max_user_idle_timeout
    )

    pipeline_metrics_aggregator = PipelineMetricsAggregator()

    # Terminations raised from inside the pipeline are handed to the engine
    # instead of cancelling the worker directly. Its handler is registered by
    # `register_event_handlers` once the task exists.
    termination_funnel = TerminationFunnelProcessor()

    if answer_supervisor is not None:
        answer_supervisor.bind(user_context_aggregator)
        engine.set_answer_supervisor(
            answer_supervisor, user_context_aggregator, max_user_idle_timeout
        )

    # Create recording audio fetcher (used by recording router, audio greetings,
    # and audio transition speech)
    fetch_audio = create_recording_audio_fetcher(
        organization_id=workflow.organization_id,
        pipeline_sample_rate=audio_config.pipeline_sample_rate,
    )
    engine.set_fetch_recording_audio(fetch_audio)

    if is_realtime and voicemail_config.get("enabled", False):
        logger.info(
            f"Disabling voicemail detection for realtime workflow run {workflow_run_id}"
        )
    # Recorded openings use the same cache in both pipeline shapes.
    if has_recordings:
        # Warm the recording cache in the background so audio is ready
        # before the first playback request.
        engine.opening.prepare(
            warm_recording_cache(
                organization_id=workflow.organization_id,
                pipeline_sample_rate=audio_config.pipeline_sample_rate,
            )
        )

    # Share one media bridge per call so all consumers use the same peer slot.
    # Only standard voice calls with an audio consumer need a bridge.
    audio_bridge = None
    call_observer = None
    create_observer = enterprise().create_call_observer
    if create_observer and not is_realtime:
        try:
            audio_bridge = CallAudioBridge(transport)
            call_observer = create_observer(audio_bridge, engine, audio_buffer)
        except Exception:  # noqa: BLE001 - Optional monitoring must not block call setup.
            logger.exception(
                "Could not create call observer for run {}", workflow_run_id
            )

    # Build the pipeline
    if is_realtime:
        pipeline = build_realtime_pipeline(
            transport,
            llm,
            audio_buffer,
            user_context_aggregator,
            assistant_context_aggregator,
            call_monitor_processor,
            # No agent worker to carry it, so the realtime service's own
            # generation stage reports from the call pipeline.
            AgentGenerationProcessor(
                generation_started_callback=engine.create_generation_started_callback(),
                llm_text_frame_callback=engine.handle_llm_text_frame,
            ),
            pipeline_metrics_aggregator,
            termination_funnel,
            opening_input=engine.opening.input_gate,
        )
    else:
        pipeline = build_pipeline(
            transport,
            stt,
            audio_buffer,
            user_context_aggregator,
            assistant_context_aggregator,
            call_monitor_processor,
            [
                AgentBridgeProcessor(
                    bus=worker_runner.bus,
                    worker_name=call_worker_name,
                    selected_visit=lambda: engine.selected_visit_id,
                    allow_inference=lambda: engine.agent_can_generate(
                        engine.active_agent
                    ),
                    generation_ready=lambda: engine.generation_ready,
                    wait_for_generation=engine.wait_for_generation_ready,
                    name=f"{call_worker_name}::AgentBridge",
                )
            ],
            pipeline_metrics_aggregator,
            termination_funnel,
            answer_supervisor=answer_supervisor,
            opening_input=engine.opening.input_gate,
            input_gate=call_observer.input_gate if call_observer else None,
        )

    # Create pipeline task with audio configuration
    task = create_pipeline_task(
        pipeline,
        workflow_run_id,
        audio_config,
        name=call_worker_name,
    )
    transcript_log_coordinator = TranscriptLogCoordinator(in_memory_logs_buffer)
    if task.turn_tracking_observer is None:
        raise RuntimeError("Transcript logging requires turn tracking to be enabled")
    transcript_log_coordinator.attach_turn_tracking_observer(
        task.turn_tracking_observer
    )

    for runtime_session in integration_runtime_sessions:
        runtime_session.attach(task)
        logger.info(
            "[integrations] attached runtime session '{}' for workflow run {}",
            runtime_session.name,
            workflow_run_id,
        )

    # Now set the task and transport output on the engine
    engine.call_worker = task
    engine.set_transport_output(transport.output())

    from api.services.observability.call_events.runtime import create_session

    call_events_session = await create_session(
        organization_id=workflow.organization_id,
        run_id=workflow_run_id,
        workflow_id=workflow_id,
        engine=engine,
    )
    if call_events_session is not None:
        call_events_session.attach(
            task, user_context_aggregator, call_monitor_processor
        )

    # Share frame-ID deduplication across the call and all agent workers.
    feedback_observer = RealtimeFeedbackObserver(
        ws_sender=ws_sender,
        logs_buffer=in_memory_logs_buffer,
        selected_visit=lambda: engine.selected_visit_id,
        call_event_recorder=(
            call_events_session.recorder if call_events_session else None
        ),
    )
    task.add_observer(feedback_observer)
    engine.greeting.log_speech = feedback_observer.log_greeting
    engine.greeting.log_background_speech = (
        feedback_observer.log_background_greeting_speech
    )
    engine.greeting.get_log_context = feedback_observer.speech_log_context

    if not is_realtime:

        def _agent_generation_callbacks(visit_id: str) -> AgentGenerationCallbacks:
            # Tagged with the visit so a retired agent finishing its last
            # generation cannot corrupt the running agent's transcript
            # correction, which is call-scoped.
            return AgentGenerationCallbacks(
                generation_started=engine.create_generation_started_callback(visit_id),
                llm_text_frame=engine.create_llm_text_frame_callback(visit_id),
            )

        agent_factory = AgentRuntimeFactory(
            organization_id=workflow.organization_id,
            workflow_run_id=workflow_run_id,
            call_worker=task,
            audio_config=audio_config,
            callbacks_factory=_agent_generation_callbacks,
            fetch_recording_audio=fetch_audio,
            has_recordings=has_recordings,
            mps_correlation_id=mps_correlation_id,
            on_agent_error=engine.handle_agent_error,
            use_draft=bool(workflow_run.extra.get("use_draft")),
            observers=[feedback_observer],
            run_definition=run_definition,
            run_model_configuration=user_config,
            stt=stt,
        )
        engine.set_agent_factory(agent_factory)
        # The agent this call starts on. Its services are populated by the
        # factory once the pre-call fetch has settled, and its worker is
        # attached once the call pipeline is running, both in the call-start
        # sequence that `register_event_handlers` runs.
        agent = engine.active_agent
        agent.workflow_id = workflow_id
        agent.definition_id = run_definition.id
        agent.workflow_name = workflow.name
        agent.is_child = True
        agent.worker = None
    else:
        # The realtime agent is call-owned: its one service is already in the
        # pipeline, so only its identity and what it runs are recorded here.
        agent = engine.active_agent
        agent.workflow_id = workflow_id
        agent.definition_id = run_definition.id
        agent.workflow_name = workflow.name
        agent.user_config = user_config
        agent.runtime_configuration = runtime_configuration

    engine.active_agent.model_configuration_snapshot = dict(
        workflow_run.model_configuration_snapshot or {}
    )

    # Initialize the engine to set the initial context with
    # System Prompt and Tools
    await engine.initialize()

    # Register latency observer to log user-to-bot response latency
    if task.user_bot_latency_observer:

        @task.user_bot_latency_observer.event_handler("on_latency_measured")
        async def on_latency_measured(observer, latency_seconds):
            message = {
                "type": RealtimeFeedbackType.LATENCY_MEASURED.value,
                "payload": {
                    "latency_seconds": latency_seconds,
                },
            }
            if ws_sender:
                try:
                    ws_message = message
                    if in_memory_logs_buffer.current_node_id:
                        ws_message = {
                            **message,
                            "node_id": in_memory_logs_buffer.current_node_id,
                            "node_name": in_memory_logs_buffer.current_node_name,
                        }
                    await ws_sender(ws_message)
                except Exception as e:
                    logger.debug(f"Failed to send latency via WebSocket: {e}")
            try:
                await in_memory_logs_buffer.append(message)
            except Exception as e:
                logger.error(f"Failed to append latency to logs buffer: {e}")

    # Register turn log handlers for all call types (WebRTC and telephony)
    register_turn_log_handlers(
        transcript_log_coordinator,
        user_context_aggregator,
        assistant_context_aggregator,
    )

    # Register event handlers — resolve provider_id for PostHog tracking
    if not user_provider_id:
        user_obj = await db_client.get_user_by_id(user_id)
        user_provider_id = str(user_obj.provider_id) if user_obj else None
    in_memory_audio_buffer = register_event_handlers(
        task,
        transport,
        workflow_run_id,
        engine=engine,
        audio_buffer=audio_buffer,
        in_memory_logs_buffer=in_memory_logs_buffer,
        transcript_log_coordinator=transcript_log_coordinator,
        pipeline_metrics_aggregator=pipeline_metrics_aggregator,
        termination_funnel=termination_funnel,
        audio_config=audio_config,
        pre_call_fetch_task=pre_call_fetch_task,
        workflow_run=workflow_run,
        organization_id=workflow.organization_id,
        run_model_configuration=user_config,
        answer_supervisor=answer_supervisor,
        user_provider_id=user_provider_id,
        integration_runtime_sessions=integration_runtime_sessions,
        call_events_session=call_events_session,
        include_transcript_end_timestamps=include_transcript_end_timestamps,
    )

    register_audio_data_handler(audio_buffer, workflow_run_id, in_memory_audio_buffer)

    stop_observer = None

    def stop_call_observer(*_):
        nonlocal stop_observer
        stop, stop_observer = stop_observer, None
        if stop:
            try:
                stop()
            except Exception:  # noqa: BLE001 - Call cleanup must still run.
                logger.exception(
                    "Could not stop call observer for run {}", workflow_run_id
                )

    if call_observer and audio_bridge:
        try:
            task.add_observer(audio_bridge)
            stop_observer = call_observer.start(
                workflow, workflow_run, feedback_observer
            )
            # Stop advertising a call when its media ends. The runner stays
            # registered for deploy draining until artifact uploads finish.
            task.add_event_handler("on_pipeline_finished", stop_call_observer)
        except Exception:  # noqa: BLE001 - Keep the call live if monitoring is unavailable.
            logger.exception(
                "Could not attach call observer for run {}", workflow_run_id
            )

    try:
        with voice_tracker:
            await run_worker_runner(worker_runner, task)
        logger.info(f"Task completed for run {workflow_run_id}")
    except asyncio.CancelledError:
        logger.warning("Received CancelledError in _run_pipeline")
    finally:
        # Startup failures and cancellation can bypass on_pipeline_finished.
        stop_call_observer()
        # Close MCP sessions here, not in engine.cleanup(). The anyio cancel
        # scopes opened by MCPClient.start() in engine.initialize() are
        # task-affine; this finally runs in the same task as initialize(),
        # whereas engine.cleanup() runs in a pipecat event-handler task.
        if call_events_session is not None:
            # Fallback for cancellation or failures in unrelated completion
            # work. Normal completion already sealed this session.
            try:
                await call_events_session.finish()
            except (Exception, asyncio.CancelledError) as exc:
                # Diagnostic failures must not skip MCP or observer cleanup.
                logger.warning(
                    "Error finalizing call events during cleanup for workflow run {} ({})",
                    workflow_run_id,
                    type(exc).__name__,
                )
        await engine.close_mcp_sessions()
        await feedback_observer.cleanup()
        logger.debug(f"Cleaned up context providers for workflow run {workflow_run_id}")
