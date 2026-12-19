import asyncio
import time

from loguru import logger

from api.constants import ENABLE_CALL_RECORDING_UPLOAD
from api.db import db_client
from api.enums import PostHogEvent, WorkflowRunState
from api.schemas.answer_supervisor import resolve_listening_window_ms
from api.services.campaign.campaign_event_publisher import (
    notify_campaign_call_completed,
)
from api.services.campaign.circuit_breaker import circuit_breaker
from api.services.configuration.run_model_configuration import (
    apply_pre_call_model_overrides,
)
from api.services.integrations import IntegrationRuntimeSession
from api.services.pipecat.audio_config import AudioConfig
from api.services.pipecat.audio_playback import HoldAudio
from api.services.pipecat.in_memory_buffers import (
    InMemoryLogsBuffer,
    InMemoryRecordingBuffers,
)
from api.services.pipecat.pipeline_metrics_aggregator import PipelineMetricsAggregator
from api.services.pipecat.pre_call_fetch import PreCallFetchResult
from api.services.pipecat.termination_funnel_processor import (
    TerminationFunnelProcessor,
    is_terminal_error,
)
from api.services.pipecat.tracing_config import get_trace_url
from api.services.pipecat.transcript_log_coordinator import TranscriptLogCoordinator
from api.services.posthog_tenant import capture_tenant_event
from api.services.workflow.initial_context import merge_external_initial_context
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow_run_artifacts import upload_workflow_run_artifacts
from api.tasks.arq import enqueue_job
from api.tasks.function_names import FunctionNames
from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
)
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.audio.audio_buffer_processor import AudioBufferProcessor
from pipecat.utils.enums import EndTaskReason


async def _capture_call_event(
    workflow_run_id: int,
    user_provider_id: str | None,
    event: str,
    extra_properties: dict | None = None,
) -> None:
    """Look up workflow_run for call metadata and fire a PostHog event.
    Meant to be run via asyncio.create_task() so it never blocks the pipeline."""
    try:
        workflow_run = await db_client.get_workflow_run_by_id(workflow_run_id)
        workflow = workflow_run.workflow if workflow_run else None
        # How the agent was created, so call volume can be attributed to the
        # builder (e.g. telephony tests/usage of a builder-born agent, which the
        # web-only web_call_initiated event cannot see).
        created_via = builder_edited = None
        if workflow is not None:
            try:
                created_via, builder_edited = await db_client.get_workflow_origin(
                    workflow.id, organization_id=workflow.organization_id
                )
            except Exception:
                # Enrichment is best-effort; never drop the call event over it.
                logger.exception("get_workflow_origin failed for call event enrichment")
        # The run id is only unique within this deployment and the run has no
        # UUID, so the event names the workflow by its UUID and not the run.
        properties = {
            "workflow_uuid": workflow.workflow_uuid if workflow else None,
            "call_type": workflow_run.mode if workflow_run else None,
            "call_direction": (
                (workflow_run.initial_context or {}).get("direction", "outbound")
                if workflow_run
                else None
            ),
            "workflow_origin": created_via,
            "builder_edited": builder_edited,
        }
        if extra_properties:
            properties.update(extra_properties)
        await capture_tenant_event(
            distinct_id=user_provider_id,
            event=event,
            organization_id=workflow.organization_id if workflow else None,
            properties=properties,
        )
    except Exception:
        logger.exception(f"Background PostHog capture failed for '{event}'")


def register_event_handlers(
    task: PipelineWorker,
    transport,
    workflow_run_id: int,
    engine: PipecatEngine,
    audio_buffer: AudioBufferProcessor,
    in_memory_logs_buffer: InMemoryLogsBuffer,
    transcript_log_coordinator: TranscriptLogCoordinator,
    pipeline_metrics_aggregator: PipelineMetricsAggregator,
    termination_funnel: TerminationFunnelProcessor,
    audio_config=AudioConfig,
    pre_call_fetch_task: "asyncio.Task[PreCallFetchResult] | None" = None,
    workflow_run=None,
    organization_id: int | None = None,
    run_model_configuration=None,
    user_provider_id: str | None = None,
    integration_runtime_sessions: list[IntegrationRuntimeSession] | None = None,
    call_events_session=None,
    include_transcript_end_timestamps: bool = False,
    answer_supervisor=None,
):
    """Register all event handlers for transport and task events.

    Args:
        pre_call_fetch_task: The Start node's pre-call fetch, already running.
        workflow_run: The run row, for applying the fetch's model overrides.
        run_model_configuration: The call-scoped configuration the run was
            authorized with; the first agent runs on it unless the fetch
            patches it.

    Returns:
        In-memory recording buffers for use by other handlers.
    """
    # Initialize in-memory buffers with proper audio configuration
    sample_rate = audio_config.pipeline_sample_rate if audio_config else 16000
    num_channels = 1  # Pipeline audio is always mono

    logger.debug(
        f"Initializing audio buffer for workflow {workflow_run_id} "
        f"with sample_rate={sample_rate}Hz, channels={num_channels}"
    )

    in_memory_audio_buffers = InMemoryRecordingBuffers(
        workflow_run_id=workflow_run_id,
        sample_rate=sample_rate,
        num_channels=num_channels,
    )
    # Track both events to ensure the initial response is only triggered after both occur
    ready_state = {
        "pipeline_started": False,
        "client_connected": False,
        "initial_response_triggered": False,
    }

    async def await_pre_call_fetch() -> PreCallFetchResult | None:
        """Wait for the Start node's fetch, ringing while the caller waits."""
        if pre_call_fetch_task is None:
            return None
        if pre_call_fetch_task.done():
            return pre_call_fetch_task.result()
        logger.info("Pre-call fetch still in progress, playing ringer while waiting")
        hold = HoldAudio(
            sample_rate=engine.hold_audio_sample_rate,
            queue_frame=transport.output().queue_frame,
            name=f"pre-call-ringer:{workflow_run_id}",
        )
        hold.start()
        try:
            return await pre_call_fetch_task
        finally:
            await hold.stop()

    async def apply_pre_call_fetch(fetched: PreCallFetchResult):
        """Fold the fetch into the call: context first, then the visit's models.

        Returns the configuration the first agent runs on.
        """
        if fetched.initial_context:
            engine._call_context_vars = merge_external_initial_context(
                engine._call_context_vars, fetched.initial_context
            )
            logger.info(
                f"Pre-call fetch complete, merged keys: "
                f"{list(fetched.initial_context.keys())}"
            )
        engine.record_context({"pre_call_fetch_outcome": fetched.outcome})
        if fetched.model_overrides is None:
            return run_model_configuration
        if not engine.active_agent.is_child:
            # A realtime agent's service is call-owned and already running.
            logger.warning(
                "Pre-call model overrides are not supported for realtime runs; "
                f"ignoring them for run {workflow_run_id}"
            )
            return run_model_configuration
        patched = await apply_pre_call_model_overrides(
            organization_id=organization_id,
            workflow_run=workflow_run,
            run_model_configuration=run_model_configuration,
            fetched=fetched,
        )
        return patched or run_model_configuration

    async def maybe_trigger_initial_response():
        """Start the conversation after both pipeline_started and client_connected events.

        The call-start sequence, the same for every transport and both
        pipeline shapes: ring until the pre-call fetch settles, fold its
        result into the call, bind the first agent's services, then prepare
        generation while recorded playback and answer supervision proceed.
        """
        if (
            ready_state["pipeline_started"]
            and ready_state["client_connected"]
            and not ready_state["initial_response_triggered"]
        ):
            ready_state["initial_response_triggered"] = True

            if answer_supervisor is not None:
                answer_supervisor.opening_deadline = engine.opening.deadline
                answer_supervisor.arm()

            asyncio.create_task(
                _capture_call_event(
                    workflow_run_id, user_provider_id, PostHogEvent.CALL_STARTED
                )
            )

            fetched = await await_pre_call_fetch()
            # A hangup while ringing ends the call; there is nobody to open for.
            if engine.is_call_disposed():
                return

            visit_configuration = run_model_configuration
            if fetched is not None:
                visit_configuration = await apply_pre_call_fetch(fetched)

            # Bind the first agent's services and record what it runs. The
            # fetch is the last thing that can change them, so this is the
            # first moment they are known.
            engine.finalize_initial_agent(visit_configuration)
            engine.active_agent.model_configuration_snapshot = dict(
                getattr(workflow_run, "model_configuration_snapshot", None) or {}
            )
            try:
                await db_client.update_workflow_run(
                    workflow_run_id,
                    initial_context={**engine._call_context_vars},
                )
            except Exception as e:
                logger.error(f"Failed to persist call-start context: {e}")

            # Recognition and recorded playback belong to the call pipeline.
            # Generation waits on this preparation only when it is needed.
            if engine.is_call_disposed():
                return
            engine.begin_initial_agent_startup()
            if answer_supervisor is not None:
                await engine.handle_answer_supervision()
                return
            # Cascade calls always use the shared opening supervisor, even when
            # machine detection is off. Realtime adapters own response generation
            # and still need their audio-retention handoff below.
            start_node = engine.active_agent.workflow.nodes.get(
                engine.active_agent.workflow.start_node_id
            )
            window_ms = resolve_listening_window_ms(start_node)
            if not await engine.opening.deadline.wait(window_ms):
                return
            gate = engine.opening.input_gate
            caller_first = bool(
                engine._is_realtime and window_ms and gate and gate.heard_speech
            )
            logger.info(
                "Opening window released: window_ms={} elapsed_ms={} path={}",
                window_ms,
                round(
                    (
                        asyncio.get_running_loop().time()
                        - engine.opening.deadline.armed_at
                    )
                    * 1000
                ),
                "caller_first" if caller_first else "silent",
            )
            if caller_first:
                if not await engine.wait_for_generation_ready():
                    return
                await engine._open_realtime_after_recorded_greeting(None)
                engine.call_monitor.activate()
                engine.opening.prepare(engine.release_opening_input())
                return
            greeting = await asyncio.to_thread(engine.get_start_greeting)
            recorded = greeting and greeting[0] in {"audio", "audio_recording_id"}
            if not recorded and not await engine.wait_for_generation_ready():
                return
            engine.call_monitor.activate()
            opening = await engine.queue_node_opening(
                node_id=engine.active_agent.workflow.start_node_id,
                previous_node_id=None,
                generate_if_no_greeting=True,
            )
            if gate is not None:
                engine.opening.prepare(engine.release_opening_input(opening.playback))

    @transport.event_handler("on_client_connected")
    async def on_client_connected(_transport, _participant):
        logger.debug("In on_client_connected callback handler")
        engine.opening.deadline.arm()
        await audio_buffer.start_recording()
        ready_state["client_connected"] = True
        await maybe_trigger_initial_response()

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(_transport, _participant):
        call_disposed = engine.is_call_disposed()

        logger.info(
            f"In on_client_disconnected callback handler. Call disposed: {call_disposed}"
        )

        # Stop recordings
        await audio_buffer.stop_recording()

        # A disconnect right after a handoff is the external PBX taking the
        # customer leg, not the caller hanging up. The reason stays distinct
        # from EndTaskReason.TRANSFER_CALL on purpose: that value drives the
        # serializer's ARI bridge-transfer strategy, whereas an external-PBX
        # transfer still wants the ordinary hangup strategy to tear down our
        # own legs.
        gathered_context = await engine.get_gathered_context()
        reason = (
            EndTaskReason.CALL_TRANSFERRED.value
            if gathered_context.get("external_pbx_transferred")
            else EndTaskReason.USER_HANGUP.value
        )

        # Caller leg dropped. If a conference transfer is in flight and the
        # destination has not yet answered, cancel the orphaned destination leg
        # so it does not answer into an empty conference. `not call_disposed`
        # skips the normal post-answer redirect (the handler disposes the run by
        # then); the `only_if_pending` claim settles the answer-vs-drop race.
        # No-op for providers without transfer cleanup.
        if (
            reason == EndTaskReason.USER_HANGUP.value
            and not call_disposed
            and workflow_run is not None
            and organization_id is not None
        ):
            try:
                from api.services.telephony.call_transfer_manager import (
                    get_call_transfer_manager,
                )
                from api.services.telephony.factory import (
                    get_telephony_provider_for_run,
                )
                from api.services.workflow.transfer_dispositions import (
                    CALLER_ABANDONED_DURING_TRANSFER,
                )

                original_call_sid = gathered_context.get("call_id")
                if original_call_sid:
                    manager = await get_call_transfer_manager()
                    context = await manager.find_transfer_context_for_call(
                        original_call_sid
                    )
                    if context:
                        provider = await get_telephony_provider_for_run(
                            workflow_run, organization_id
                        )
                        if provider.supports_transfer_cleanup():
                            if await manager.abort_transfer_if_caller_gone(
                                context, provider
                            ):
                                reason = CALLER_ABANDONED_DURING_TRANSFER
            except Exception as error:
                logger.warning(
                    f"Transfer caller-gone cleanup failed: {error}"
                )

        await engine.end_call_with_reason(reason, abort_immediately=True)

    @task.event_handler("on_pipeline_started")
    async def on_pipeline_started(_task: PipelineWorker, _frame: Frame):
        logger.debug("In on_pipeline_started callback handler")
        ready_state["pipeline_started"] = True
        await maybe_trigger_initial_response()

    outcome_lock = asyncio.Lock()
    outcome_recorded = False

    async def _record_pipeline_outcome() -> None:
        """Own campaign health accounting for every provider, including ARI.

        A carrier's completed callback only means the phone call ended. The
        engine's final status tells us whether its pipeline failed. Keep this
        independent of artifact/observer finalization and ignore unfinished
        teardown rather than inventing a successful outcome.
        """
        nonlocal outcome_recorded
        try:
            async with outcome_lock:
                if outcome_recorded:
                    return
                gathered_context = await engine.get_gathered_context()
                call_status = gathered_context.get("call_status")
                if (
                    not call_status
                    or call_status == EndTaskReason.SYSTEM_CANCELLED.value
                ):
                    # Bare framework cancellation has no reliable call outcome.
                    # Do not invent either a success or a provider failure.
                    return
                is_failure = call_status in {
                    EndTaskReason.PIPELINE_ERROR.value,
                    EndTaskReason.UNEXPECTED_ERROR.value,
                }
                run = await db_client.get_workflow_run_by_id(workflow_run_id)
                if run and run.campaign_id:
                    await circuit_breaker.record_and_evaluate(
                        campaign_id=run.campaign_id,
                        is_failure=is_failure,
                        workflow_run_id=workflow_run_id,
                        reason=call_status,
                    )
                outcome_recorded = True
                if is_failure:
                    asyncio.create_task(
                        _capture_call_event(
                            workflow_run_id,
                            user_provider_id,
                            PostHogEvent.CALL_FAILED,
                            extra_properties={"error_reason": call_status},
                        )
                    )
        except Exception as e:
            logger.opt(exception=True).error(
                f"Error recording circuit breaker outcome: {e}"
            )

    async def dispose_call(reason: str, error: ErrorFrame | None = None) -> None:
        """Dispose of a call whose pipeline asked to stop.

        The engine queues the terminal frame itself once it is done, so this is
        what actually ends the pipeline. Everything that must be recorded
        against the run happens before that, in order, rather than in a
        separate task racing the shutdown.
        """
        if error is not None:
            logger.error(f"Pipeline error for workflow run {workflow_run_id}: {error}")
        await engine.end_call_with_reason(reason, abort_immediately=True)

    termination_funnel.set_termination_handler(dispose_call)

    @task.event_handler("on_pipeline_error")
    async def on_pipeline_error(_task: PipelineWorker, frame: Frame):
        # Pipecat emits recoverable ErrorFrames for reconnect/retry paths. The
        # observer classifies them; only an error the call cannot survive
        # disposes of it.
        if isinstance(frame, ErrorFrame) and not is_terminal_error(frame):
            return
        # Only errors raised by the input transport get this far: the funnel
        # intercepts every other terminal ErrorFrame on its way up the pipeline
        # and disposes of the call through the same path. Reaching here means
        # the worker is about to cancel the pipeline on its own, so this is a
        # race the funnel cannot close -- see TerminationFunnelProcessor.
        await dispose_call(
            EndTaskReason.PIPELINE_ERROR.value,
            frame if isinstance(frame, ErrorFrame) else None,
        )

    @task.event_handler("on_pipeline_finished")
    async def on_pipeline_finished(
        task: PipelineWorker,
        _frame: Frame,
    ):
        logger.debug("In on_pipeline_finished callback handler")

        # Count the final call outcome once, including agent-worker failures
        # that bypassed the funnel. Observer or persistence errors below must
        # not suppress this independently protected accounting path.
        await _record_pipeline_outcome()

        # Turn and feedback observers run on independent queues. Drain them
        # before finalizing immutable transcripts and taking the DB snapshot.
        await task.wait_for_observers()
        await transcript_log_coordinator.flush()

        workflow_run = await db_client.get_workflow_run_by_id(workflow_run_id)

        # Stop recordings
        await audio_buffer.stop_recording()

        # Add trace URL if available (must be done before conversation tracing ends)
        if task.turn_trace_observer:
            trace_id = task.turn_trace_observer.get_trace_id()
            if trace_id:
                trace_url = get_trace_url(trace_id)
                if trace_url:
                    engine.record_context({"trace_url": trace_url})
                    logger.debug(f"Added trace URL to gathered_context: {trace_url}")

        try:
            has_user_speech = in_memory_logs_buffer.contains_user_speech()
        except Exception:
            has_user_speech = False

        engine.record_call_tags(["user_speech"] if has_user_speech else [])

        # Take the persistence snapshot after every writer has had its say. Keys
        # other processes put on this run -- AMD results, ARI transfer state,
        # campaign retry tags -- are not merged in here: `update_workflow_run` reconciles
        # them under a row lock at write time, so re-merging a staler unlocked
        # copy would only be a second, worse answer.
        await engine.finish_tool_calls()
        gathered_context = await engine.get_gathered_context()
        final_extraction = engine.final_extraction_metadata()

        # Store disposition code in workflow for dynamic filtering
        disposition_code = gathered_context.get("mapped_call_disposition")
        if disposition_code and workflow_run and not final_extraction:
            try:
                await db_client.add_call_disposition_code(
                    workflow_run.workflow_id, disposition_code
                )
            except Exception as e:
                logger.opt(exception=True).error(
                    f"Error storing disposition code in workflow: {e}",
                )

        # Clean up engine resources (including voicemail detector)
        integration_logs: dict[str, object] = {}
        for runtime_session in integration_runtime_sessions or []:
            try:
                session_logs = await runtime_session.on_call_finished(
                    gathered_context=gathered_context
                )
                if session_logs:
                    integration_logs.update(session_logs)
            except Exception as e:
                logger.opt(exception=True).error(
                    f"Error finalizing integration runtime session '{runtime_session.name}': {e}",
                )

        if call_events_session is not None:
            try:
                await call_events_session.finish(gathered_context)
            except (Exception, asyncio.CancelledError) as exc:
                # Optional diagnostics must not prevent cleanup, completion
                # persistence or campaign notification, even if cancelled.
                logger.warning(
                    "Error finalizing call events for workflow run {} ({})",
                    workflow_run_id,
                    type(exc).__name__,
                )

        await engine.cleanup()

        # ------------------------------------------------------------------
        # Close Smart-Turn WebSocket if the transport's analyzer supports it
        # ------------------------------------------------------------------
        try:
            turn_analyzer = None

            # Most transports store their params (with turn_analyzer) directly.
            if hasattr(transport, "_params") and transport._params:
                turn_analyzer = getattr(transport._params, "turn_analyzer", None)

            # Fallback: some transports expose params through input() instance.
            if turn_analyzer is None and hasattr(transport, "input"):
                try:
                    input_transport = transport.input()
                    if input_transport and hasattr(input_transport, "_params"):
                        turn_analyzer = getattr(
                            input_transport._params, "turn_analyzer", None
                        )
                except Exception:
                    pass

            if turn_analyzer and hasattr(turn_analyzer, "close"):
                await turn_analyzer.close()
                logger.debug("Closed turn analyzer websocket")
        except Exception as exc:
            logger.warning(f"Failed to close Smart-Turn analyzer gracefully: {exc}")

        usage_info = pipeline_metrics_aggregator.get_all_usage_metrics_serialized()

        logger.debug(
            "Usage metrics: {}, gathered context keys: {}",
            usage_info,
            list(gathered_context),
        )

        logs_update: dict[str, object] = engine.final_extraction_logs()
        if not in_memory_logs_buffer.is_empty:
            try:
                feedback_events = in_memory_logs_buffer.get_events()
                logs_update["realtime_feedback_events"] = feedback_events
                logger.debug(
                    f"Saved {len(feedback_events)} feedback events to workflow run logs"
                )
            except Exception as e:
                logger.opt(exception=True).error(
                    f"Error saving realtime feedback logs: {e}"
                )
        else:
            logger.info("Logs buffer is empty, skipping save")

        logs_update.update(integration_logs)
        completion: dict[str, object] = {
            "status": "pending",
            "created_at": time.time(),
        }
        if final_extraction:
            completion["final_extraction"] = final_extraction

        await db_client.update_workflow_run(
            run_id=workflow_run_id,
            usage_info=usage_info,
            gathered_context=gathered_context,
            logs=logs_update,
            extra={"workflow_completion": completion},
            is_completed=True,
            state=WorkflowRunState.COMPLETED.value,
        )
        await notify_campaign_call_completed(
            workflow_run.campaign_id if workflow_run else None, workflow_run_id
        )

        asyncio.create_task(
            _capture_call_event(
                workflow_run_id, user_provider_id, PostHogEvent.CALL_COMPLETED
            )
        )

        # Upload artifacts straight from the in-memory buffers so nothing has
        # to cross a process/host boundary via temp files. Must complete
        # before the completion job is enqueued so QA and webhooks see the
        # artifacts in storage.
        try:
            mixed_audio_wav = None
            user_audio_wav = None
            bot_audio_wav = None

            if not ENABLE_CALL_RECORDING_UPLOAD:
                logger.info(
                    "Call recording upload is disabled "
                    "(ENABLE_CALL_RECORDING_UPLOAD=false), skipping audio upload"
                )
            else:
                if not in_memory_audio_buffers.mixed.is_empty:
                    mixed_audio_wav = await in_memory_audio_buffers.mixed.to_wav_bytes()
                else:
                    logger.info("Audio buffer is empty, skipping upload")

                if not in_memory_audio_buffers.user.is_empty:
                    user_audio_wav = await in_memory_audio_buffers.user.to_wav_bytes()
                else:
                    logger.info("User audio buffer is empty, skipping upload")

                if not in_memory_audio_buffers.bot.is_empty:
                    bot_audio_wav = await in_memory_audio_buffers.bot.to_wav_bytes()
                else:
                    logger.info("Bot audio buffer is empty, skipping upload")

            transcript_text = in_memory_logs_buffer.generate_transcript_text(
                include_end_timestamps=include_transcript_end_timestamps
            )
            if not transcript_text:
                logger.info("No transcript events in logs buffer, skipping upload")

            await upload_workflow_run_artifacts(
                workflow_run_id,
                mixed_audio_wav=mixed_audio_wav,
                user_audio_wav=user_audio_wav,
                bot_audio_wav=bot_audio_wav,
                transcript_text=transcript_text,
            )
        except Exception as e:
            logger.opt(exception=True).error(f"Error uploading call artifacts: {e}")

        # Combined task: runs integrations (including QA), then calculates
        # cost (so QA token usage is captured in usage_info)
        await enqueue_job(
            FunctionNames.PROCESS_WORKFLOW_COMPLETION,
            workflow_run_id,
            _job_id=f"workflow-completion-{workflow_run_id}",
        )

    # Return the buffer so it can be passed to other handlers
    return in_memory_audio_buffers


def register_audio_data_handler(
    audio_buffer: AudioBufferProcessor,
    workflow_run_id,
    in_memory_buffers: InMemoryRecordingBuffers,
):
    """Register event handler for audio data"""
    logger.info(f"Registering audio data handler for workflow run {workflow_run_id}")

    @audio_buffer.event_handler("on_audio_data")
    async def on_audio_data(buffer, audio, sample_rate, num_channels):
        if not audio:
            return

        try:
            await in_memory_buffers.mixed.append(audio)
        except MemoryError as e:
            logger.error(f"Mixed audio buffer full: {e}")

    @audio_buffer.event_handler("on_track_audio_data")
    async def on_track_audio_data(
        buffer, user_audio, bot_audio, sample_rate, num_channels
    ):
        try:
            if user_audio:
                await in_memory_buffers.user.append(user_audio)
            if bot_audio:
                await in_memory_buffers.bot.append(bot_audio)
        except MemoryError as e:
            logger.error(f"Track audio buffer full: {e}")
