"""Custom tool management for PipecatEngine.

This module handles fetching, registering, and executing user-defined tools
during workflow execution.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.frames.frames import FunctionCallResultProperties
from pipecat.services.llm_service import FunctionCallParams
from pipecat.utils.enums import EndTaskReason

from api.db import db_client
from api.enums import ToolCategory, WorkflowRunMode
from api.services.pipecat.audio_playback import play_audio_loop
from api.services.pipecat.speech_playback import PlaybackOutcome, SpeechPlayback
from api.services.telephony.call_transfer_manager import get_call_transfer_manager
from api.services.telephony.external_pbx import resolve_external_pbx_field_mappings
from api.services.telephony.factory import get_telephony_provider_for_run
from api.services.telephony.transfer_event_protocol import (
    TransferContext,
    TransferEvent,
    TransferEventType,
)
from api.services.workflow.tool_messages import (
    first_start_message,
    speech_source,
    tool_messages,
)
from api.services.workflow.tools.calculator import get_calculator_tools, safe_calculator
from api.services.workflow.tools.custom_tool import (
    execute_http_tool,
    tool_to_function_schema,
)
from api.services.workflow.tools.transfer_resolver import (
    TransferResolutionError,
    resolve_transfer_config,
)
from api.services.workflow.transfer_dispositions import (
    CALLER_ABANDONED_DURING_TRANSFER,
)
from api.services.workflow.transfer_introduction import prepare_transfer_introduction
from api.utils.template_renderer import render_template

if TYPE_CHECKING:
    from api.services.workflow.mcp_tool_session import McpToolSession
    from api.services.workflow.pipecat_engine import PipecatEngine


_TRANSFER_PLAYBACK_START_TIMEOUT_SECS = 5.0
_TRANSFER_PLAYBACK_FINISH_TIMEOUT_SECS = 30.0
_TRANSFER_EXTERNAL_PBX_API_TIMEOUT_SECS = 30.0
_TRANSFER_POST_HANDOFF_DELAY_SECS = 4.0
# A transfer introduction delays the destination's readiness signal by the
# clip's playback. The clip is capped at ~15s (synthesize_speech max_duration),
# so this grace -- added to the wait but NOT the ring timeout -- keeps a valid
# introduction from tripping the completion timeout, for providers that only
# report readiness on conference-join (e.g. Cloudonix).
_TRANSFER_INTRODUCTION_WAIT_GRACE_SECS = 20.0


def _render_transfer_destination(
    destination_template: Any,
    call_context_vars: Optional[Dict[str, Any]],
    gathered_context_vars: Optional[Dict[str, Any]],
) -> str:
    """Resolve a transfer destination template into a concrete provider target."""

    initial_context = (call_context_vars or {}).copy()
    render_context: Dict[str, Any] = {
        **initial_context,
        "initial_context": initial_context,
        "gathered_context": dict(gathered_context_vars or {}),
    }
    rendered = render_template(destination_template, render_context)
    if rendered is None:
        return ""
    return str(rendered).strip()


def get_function_schema(
    function_name: str,
    description: str,
    *,
    properties: Dict[str, Any] | None = None,
    required: List[str] | None = None,
) -> FunctionSchema:
    """Create a FunctionSchema definition that can later be transformed into
    the provider-specific format (OpenAI, Gemini, etc.).

    The helper keeps the public signature backward-compatible – callers that
    only pass ``function_name`` and ``description`` continue to work and will
    define a parameter-less function.
    """

    return FunctionSchema(
        name=function_name,
        description=description,
        properties=properties or {},
        required=required or [],
    )


def _build_transfer_record(result: dict) -> dict:
    """Build the single ``transfer_result`` object persisted to gathered_context.

    Pure: derives the record from a standardized transfer result dict. A
    success is any ``destination_answered`` outcome; everything else is a
    failure. Fields the caller does not know stay null rather than guessed.
    Shared by the normal transfer path and the external-PBX success path so
    the recorded shape is identical regardless of how the transfer completed.
    """

    def _iso_ts(value):
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        return str(value)

    action = result.get("action", "")
    succeeded = action == "destination_answered"
    return {
        "attempted": True,
        "status": "success" if succeeded else "failed",
        "reason": None if succeeded else (result.get("reason") or "unknown"),
        "provider": result.get("provider"),
        "destination": result.get("destination"),
        "transfer_call_sid": result.get("transfer_call_sid"),
        "original_call_sid": result.get("original_call_sid"),
        "transfer_id": result.get("transfer_id"),
        "telephony_error_code": result.get("telephony_error_code"),
        "telephony_sip_code": result.get("telephony_sip_code"),
        "initiated_at": _iso_ts(result.get("initiated_at")),
        # When we concluded the attempt (event received or timeout) -- NOT when
        # the underlying call ended, which we cannot observe.
        "resolved_at": datetime.now(timezone.utc).isoformat(),
    }


class CustomToolManager:
    """Manager for custom tool registration and execution.

    This class handles:
      1. Fetching tools from the database based on tool UUIDs
      2. Converting tools to LLM function schemas
      3. Registering tool execution handlers with the LLM
      4. Executing tools when invoked by the LLM
    """

    def __init__(self, engine: "PipecatEngine", agent=None) -> None:
        self._engine = engine
        self._agent = agent or engine.active_agent

    async def _play_tool_message(
        self, definition: dict, *, append_to_context: bool = False
    ) -> SpeechPlayback | None:
        """Control tools retain their playback policy using the shared format."""
        message = first_start_message(definition)
        if message is None:
            return None
        return await self._engine.queue_speech(
            **speech_source(message), append_to_context=append_to_context
        )

    async def get_organization_id(self) -> Optional[int]:
        """Get the organization ID from the engine (shared cache)."""
        return await self._engine._get_organization_id()

    async def get_tool_schemas(
        self, tool_uuids: list[str], mcp_tool_filters=None
    ) -> list[FunctionSchema]:
        organization_id = await self.get_organization_id()
        if not organization_id:
            return []
        return await load_tool_schemas(
            organization_id,
            tool_uuids,
            mcp_sessions=self._agent.mcp_sessions,
            mcp_tool_filters=mcp_tool_filters,
        )

    async def register_handlers(
        self,
        tool_uuids: list[str],
        mcp_tool_filters: Optional[dict[str, list[str]]] = None,
    ) -> None:
        """Register custom tool execution handlers with the LLM.

        Args:
            tool_uuids: List of tool UUIDs to register handlers for
            mcp_tool_filters: Optional per-node filter mapping tool_uuid → list of
                raw MCP tool names to expose. None (default) exposes all tools.
                Empty dict or entry with [] suppresses all tools for that uuid.
        """
        organization_id = await self.get_organization_id()
        if not organization_id:
            logger.warning(
                "Cannot register custom tool handlers: organization_id not available"
            )
            return

        try:
            tools = await db_client.get_tools_by_uuids(tool_uuids, organization_id)

            for tool in tools:
                if tool.category == ToolCategory.CALCULATOR.value:
                    self._register_calculator_handler()
                    logger.debug(
                        f"Registered calculator tool handler "
                        f"(tool_uuid: {tool.tool_uuid})"
                    )
                    continue

                if tool.category == ToolCategory.MCP.value:
                    session = self._agent.mcp_sessions.get(tool.tool_uuid)
                    if session is None or not session.available:
                        logger.warning(
                            f"MCP tool '{tool.name}' ({tool.tool_uuid}) "
                            f"unavailable; skipping handler registration"
                        )
                        continue
                    allowed = (
                        None
                        if mcp_tool_filters is None
                        else set(mcp_tool_filters.get(tool.tool_uuid, []))
                    )
                    mcp_schemas = session.function_schemas(allowed)
                    for fs in mcp_schemas:
                        self._agent.llm.register_function(
                            fs.name,
                            self._agent.bind_tool(
                                self._engine,
                                self._create_mcp_handler(session, fs.name),
                                timeout_secs=session.call_timeout_secs,
                                messages=tool_messages(tool.definition),
                            ),
                            timeout_secs=session.call_timeout_secs,
                        )
                    logger.debug(
                        f"Registered {len(mcp_schemas)} MCP "
                        f"handlers for tool '{tool.name}' ({tool.tool_uuid})"
                    )
                    continue

                schema = tool_to_function_schema(tool)
                function_name = schema["function"]["name"]

                # Create and register the handler
                handler, timeout_secs = self._create_handler(tool, function_name)
                # End-call and transfer-call tools are workflow-control
                # boundaries even though they do not necessarily select another
                # graph node. Give them the same ordering guarantees as an
                # explicit node-transition function.
                is_node_transition = tool.category in {
                    ToolCategory.END_CALL.value,
                    ToolCategory.TRANSFER_CALL.value,
                    ToolCategory.TRANSFER_AGENT.value,
                }
                self._agent.llm.register_function(
                    function_name,
                    self._agent.bind_tool(
                        self._engine,
                        handler,
                        is_node_transition=is_node_transition,
                        timeout_secs=timeout_secs,
                        messages=tool_messages(tool.definition)
                        if not is_node_transition
                        else None,
                    ),
                    timeout_secs=timeout_secs,
                    is_node_transition=is_node_transition,
                )

                logger.debug(
                    f"Registered custom tool handler: {function_name} "
                    f"(tool_uuid: {tool.tool_uuid})"
                )

        except Exception as e:
            logger.error(f"Failed to register custom tool handlers: {e}")

    def _create_handler(self, tool: Any, function_name: str):
        """Create a handler function for a tool based on its category.

        Args:
            tool: The ToolModel instance
            function_name: The function name used by the LLM

        Returns:
            Async handler function for the tool
        """
        timeout_secs: Optional[float] = None

        if tool.category == ToolCategory.END_CALL.value:
            handler = self._create_end_call_handler(tool, function_name)
        elif tool.category == ToolCategory.TRANSFER_AGENT.value:
            # The handler returns as soon as the handoff is accepted; the
            # handoff itself runs on an engine-owned task well past this
            # deadline.
            timeout_secs = 10.0
            handler = self._create_transfer_agent_handler(tool, function_name)
        elif tool.category == ToolCategory.TRANSFER_CALL.value:
            timeout_secs = self._transfer_handler_timeout_secs(tool)
            handler = self._create_transfer_call_handler(tool, function_name)
        else:
            timeout_ms = ((tool.definition or {}).get("config", {}) or {}).get(
                "timeout_ms", 5000
            )
            timeout_secs = float(timeout_ms) / 1000
            handler = self._create_http_tool_handler(tool, function_name)

        return handler, timeout_secs

    def _transfer_handler_timeout_secs(self, tool: Any) -> float:
        config = (tool.definition or {}).get("config", {}) or {}
        try:
            transfer_timeout = int(config.get("timeout", 30))
        except (TypeError, ValueError):
            transfer_timeout = 30
        transfer_timeout = min(max(transfer_timeout, 5), 120)

        resolver_timeout = 0.0
        resolver = config.get("resolver")
        if config.get("destination_source", "static") == "dynamic" and isinstance(
            resolver, dict
        ):
            try:
                resolver_timeout = float(resolver.get("timeout_ms", 3000)) / 1000.0
            except (TypeError, ValueError):
                resolver_timeout = 3.0
            resolver_timeout = min(max(resolver_timeout, 0.5), 5.0)

        # The function-call deadline wraps every sequential transfer phase.
        # In particular, external-PBX handoff waits for caller-facing speech,
        # then makes a provider request (VICIdial caps this at 30s), and finally
        # allows the remote PBX to redirect the customer before local teardown.
        return (
            float(transfer_timeout)
            + resolver_timeout
            + _TRANSFER_PLAYBACK_START_TIMEOUT_SECS
            + _TRANSFER_PLAYBACK_FINISH_TIMEOUT_SECS
            + _TRANSFER_EXTERNAL_PBX_API_TIMEOUT_SECS
            + _TRANSFER_POST_HANDOFF_DELAY_SECS
        )

    def _register_calculator_handler(self) -> None:
        """Register the built-in calculator function with the LLM."""

        async def calculate_func(function_call_params: FunctionCallParams) -> None:
            logger.info("LLM Function Call EXECUTED: safe_calculator")
            logger.info(f"Arguments: {function_call_params.arguments}")
            try:
                expr = function_call_params.arguments.get("expression", "")
                result = safe_calculator(expr)
                await function_call_params.result_callback(
                    {"expression": expr, "result": result}
                )
            except Exception as e:
                await function_call_params.result_callback({"error": str(e)})

        self._agent.llm.register_function(
            "safe_calculator", self._agent.bind_tool(self._engine, calculate_func)
        )

    def _create_http_tool_handler(self, tool: Any, function_name: str):
        """Create a handler function for an HTTP API tool.

        Args:
            tool: The ToolModel instance
            function_name: The function name used by the LLM

        Returns:
            Async handler function for the HTTP API tool
        """

        async def http_tool_handler(
            function_call_params: FunctionCallParams,
        ) -> None:
            logger.info(f"HTTP Tool EXECUTED: {function_name}")
            logger.info(f"Arguments: {function_call_params.arguments}")

            try:
                result = await execute_http_tool(
                    tool=tool,
                    arguments=function_call_params.arguments,
                    call_context_vars=self._engine._call_context_vars,
                    gathered_context_vars=self._engine._gathered_context,
                    organization_id=await self.get_organization_id(),
                )

                await function_call_params.result_callback(result)

            except Exception as e:
                logger.error(f"HTTP tool '{function_name}' execution failed: {e}")
                await function_call_params.result_callback(
                    {"status": "error", "error": str(e)}
                )

        return http_tool_handler

    def _create_mcp_handler(self, session: "McpToolSession", function_name: str):
        """Create a handler that proxies an LLM function call to a live MCP
        session. Errors are returned to the LLM as structured text so the
        agent can recover verbally; the call is never crashed."""

        async def mcp_tool_handler(
            function_call_params: FunctionCallParams,
        ) -> None:
            logger.info(f"MCP Tool EXECUTED: {function_name}")
            logger.info(f"Arguments: {function_call_params.arguments}")
            try:
                result = await session.call(
                    function_name, function_call_params.arguments or {}
                )
                await function_call_params.result_callback(result)
            except Exception as e:
                logger.error(f"MCP tool '{function_name}' failed: {e}")
                await function_call_params.result_callback(
                    {"status": "error", "error": str(e)}
                )

        return mcp_tool_handler

    def _create_end_call_handler(self, tool: Any, function_name: str):
        """Create a handler function for an end call tool.

        Args:
            tool: The ToolModel instance
            function_name: The function name used by the LLM

        Returns:
            Async handler function for the end call tool
        """
        # Don't run LLM after end call - we're terminating
        properties = FunctionCallResultProperties(run_llm=False)

        async def end_call_handler(
            function_call_params: FunctionCallParams,
        ) -> None:
            logger.info(f"End Call Tool EXECUTED: {function_name}")

            try:
                # Get the end call configuration
                config = tool.definition.get("config", {})

                # Handle end call reason if enabled
                end_call_reason_enabled = config.get("endCallReason", False)
                if end_call_reason_enabled:
                    raw_reason = function_call_params.arguments.get("reason")
                    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
                    if reason:
                        logger.info(f"End call reason: {reason}")
                        self._engine.set_call_disposition(reason)
                    else:
                        logger.info(
                            "No end call reason provided; using call status as "
                            "the disposition fallback"
                        )
                    call_tags = self._engine._gathered_context.get("call_tags", [])
                    if "end_call_tool" not in call_tags:
                        call_tags.append("end_call_tool")
                    self._engine._gathered_context["call_tags"] = call_tags

                # Send result callback first
                await function_call_params.result_callback(
                    {"status": "success", "action": "ending_call"},
                    properties=properties,
                )

                speech = await self._play_tool_message(tool.definition)
                if speech is not None and speech.outcome not in (
                    PlaybackOutcome.FAILED,
                    PlaybackOutcome.SKIPPED,
                    PlaybackOutcome.CLOSED,
                ):
                    await speech.wait()
                    await self._engine.end_call_with_reason(
                        EndTaskReason.END_CALL.value,
                        abort_immediately=False,
                    )
                else:
                    # No message - end call immediately
                    logger.info("Ending call immediately (no goodbye message)")
                    await self._engine.end_call_with_reason(
                        EndTaskReason.END_CALL.value, abort_immediately=True
                    )

            except Exception as e:
                logger.error(f"End call tool '{function_name}' execution failed: {e}")
                # Still try to end the call even if there's an error
                await self._engine.end_call_with_reason(
                    EndTaskReason.UNEXPECTED_ERROR.value, abort_immediately=True
                )

        return end_call_handler

    def _create_transfer_agent_handler(self, tool: Any, function_name: str):
        """Create a handler that hands the live call to another Dograh agent.

        The handler's job ends the moment the handoff is accepted. Announcing,
        holding, preparing the destination and activating it all run on an
        engine-owned task: they outlast the tool's deadline, and they must
        survive the caller interrupting, which cancels the aggregator's
        ``on_context_updated`` tasks.
        """

        async def transfer_agent_handler(
            function_call_params: FunctionCallParams,
        ) -> None:
            from api.services.workflow.agent_transfer import TransferRequest

            engine = self._engine
            logger.info(f"Transfer Agent Tool EXECUTED: {function_name}")

            config = (tool.definition or {}).get("config", {}) or {}

            async def refuse(code: str, message: str) -> None:
                # No properties: the agent gets its result and generates a
                # reply, so the caller hears why nothing happened.
                logger.warning(f"Transfer via '{function_name}' refused: {code}")
                await function_call_params.result_callback(
                    {"status": "transfer_failed", "reason": code, "message": message}
                )

            if not engine.agent_transfer_enabled:
                await refuse(
                    "transfer_unavailable",
                    "Transferring to another agent is not available on this call. "
                    "Continue helping the caller yourself.",
                )
                return

            workflow_id = config.get("workflow_id")
            if not isinstance(workflow_id, int):
                await refuse(
                    "destination_misconfigured",
                    "That transfer is not configured correctly. Continue "
                    "helping the caller yourself.",
                )
                return

            message = first_start_message(tool.definition)
            announcement = message.text if message and message.type == "text" else None
            announcement = (
                await asyncio.to_thread(engine._format_prompt, str(announcement))
                if announcement
                else None
            )

            greeting_mode = config.get("greeting_mode", "start_greeting")
            introduction = (
                config.get("introduction")
                if greeting_mode == "introduce_and_continue"
                else None
            )
            request = TransferRequest(
                destination_workflow_id=workflow_id,
                # The tool's own name is what the caller-facing recovery
                # message and the run record refer to.
                destination_label=tool.name,
                origin_visit_id=self._agent.visit_id,
                announcement=announcement,
                greeting_mode=greeting_mode,
                # Formatted like the announcement so template variables apply.
                introduction=(
                    await asyncio.to_thread(engine._format_prompt, str(introduction))
                    if introduction
                    else None
                ),
            )

            if not engine.transfer_coordinator.accept(request):
                await refuse(
                    "transfer_in_progress",
                    "A transfer is already under way. Wait for it to finish.",
                )
                return

            context_ready = asyncio.Event()
            engine.transfer_coordinator.start(request, context_ready=context_ready)

            async def on_context_updated() -> None:
                # Runs once the tool result is committed to the conversation,
                # so the handoff snapshot contains it rather than racing it.
                context_ready.set()

            await function_call_params.result_callback(
                {"status": "transferring", "message": "Connecting the caller now."},
                # The caller is about to hear the transfer message and then a
                # ringer; another generation from this agent would talk over
                # both, and it is being handed off regardless of what it says.
                properties=FunctionCallResultProperties(
                    run_llm=False,
                    on_context_updated=on_context_updated,
                ),
            )

        return transfer_agent_handler

    def _create_transfer_call_handler(self, tool: Any, function_name: str):
        """Create a handler function for a transfer call tool.

        Args:
            tool: The ToolModel instance
            function_name: The function name used by the LLM

        Returns:
            Async handler function for the transfer call tool
        """

        properties = FunctionCallResultProperties(run_llm=False)

        async def transfer_call_handler(
            function_call_params: FunctionCallParams,
        ) -> None:
            logger.info(f"Transfer Call Tool EXECUTED: {function_name}")
            logger.info(
                "Transfer call arguments received "
                f"argument_keys={list((function_call_params.arguments or {}).keys())}"
            )

            try:
                # Get the transfer call configuration
                config = tool.definition.get("config", {})
                destination = config.get("destination", "")
                timeout_seconds = config.get("timeout", 30)
                raw_call_disposition = config.get("call_disposition")
                configured_call_disposition = (
                    raw_call_disposition.strip()
                    if isinstance(raw_call_disposition, str)
                    else None
                ) or None

                # Check if this is a WebRTC call - transfers are not supported
                workflow_run = await db_client.get_workflow_run_by_id(
                    self._engine._workflow_run_id
                )
                if workflow_run.mode == WorkflowRunMode.TEXTCHAT.value:
                    textchat_error_result = {
                        "status": "failed",
                        "message": "I'm sorry, but call transfers are not available in text chat tests.",
                        "action": "transfer_failed",
                        "reason": "textchat_not_supported",
                    }
                    await self._handle_transfer_result(
                        textchat_error_result, function_call_params, properties
                    )
                    return
                if workflow_run.mode in [
                    WorkflowRunMode.WEBRTC.value,
                    WorkflowRunMode.SMALLWEBRTC.value,
                ]:
                    webrtc_error_result = {
                        "status": "failed",
                        "message": "I'm sorry, but call transfers are not available for web calls. Please try a telephony call.",
                        "action": "transfer_failed",
                        "reason": "webrtc_not_supported",
                    }
                    await self._handle_transfer_result(
                        webrtc_error_result, function_call_params, properties
                    )
                    return

                # Get organization ID for resolver/provider configuration
                organization_id = await self.get_organization_id()
                if not organization_id:
                    validation_error_result = {
                        "status": "failed",
                        "message": "I'm sorry, there's an issue with this call transfer. Please contact support.",
                        "action": "transfer_failed",
                        "reason": "no_organization_id",
                    }
                    await self._handle_transfer_result(
                        validation_error_result, function_call_params, properties
                    )
                    return

                external_pbx_call = (
                    getattr(workflow_run, "initial_context", None) or {}
                ).get("external_pbx_call")
                # Compatibility for calls that started before the migration.
                external_pbx_call = external_pbx_call or (
                    getattr(workflow_run, "initial_context", None) or {}
                ).get("upstream_pbx")
                destination_source = config.get("destination_source", "static")
                if external_pbx_call or destination_source == "context_mapping":
                    # Context routing and external-PBX lead-field mappings must
                    # see current conversation-derived values. This flush is
                    # repeatable because a failed transfer resumes the agent.
                    await self._engine.flush_variable_extraction()

                resolver = config.get("resolver") if isinstance(config, dict) else None
                is_dynamic_transfer = config.get(
                    "destination_source", "static"
                ) == "dynamic" and isinstance(resolver, dict)

                if is_dynamic_transfer and resolver.get("wait_message"):
                    await self._engine.queue_text_message(str(resolver["wait_message"]))

                try:
                    resolved_transfer = await resolve_transfer_config(
                        tool=tool,
                        config=config,
                        arguments=function_call_params.arguments or {},
                        call_context_vars=self._engine._call_context_vars,
                        gathered_context_vars=self._engine._gathered_context,
                        organization_id=organization_id,
                        workflow_run_id=self._engine._workflow_run_id,
                    )
                    destination = resolved_transfer.destination
                    timeout_seconds = resolved_transfer.timeout_seconds
                except TransferResolutionError as e:
                    validation_error_result = {
                        "status": "failed",
                        "message": "I'm sorry, but I couldn't find a valid destination for this transfer.",
                        "action": "transfer_failed",
                        "reason": e.reason,
                    }
                    await self._handle_transfer_result(
                        validation_error_result, function_call_params, properties
                    )
                    return

                # Validate destination phone number
                if not destination or not destination.strip():
                    validation_error_result = {
                        "status": "failed",
                        "message": "I'm sorry, but I don't have a phone number configured for the transfer. Please contact support to set up call transfer.",
                        "action": "transfer_failed",
                        "reason": "no_destination",
                    }
                    await self._handle_transfer_result(
                        validation_error_result, function_call_params, properties
                    )
                    return

                provider = await get_telephony_provider_for_run(
                    workflow_run, organization_id
                )

                if resolved_transfer.message:
                    speech = await self._engine.queue_speech(resolved_transfer.message)
                else:
                    speech = await self._play_tool_message(tool.definition)

                if external_pbx_call:
                    transfer_disposition = (
                        configured_call_disposition
                        or EndTaskReason.CALL_TRANSFERRED.value
                    )
                    workflow_configurations = (
                        await db_client.get_workflow_run_configurations(
                            self._engine._workflow_run_id, organization_id
                        )
                    )
                    field_updates = resolve_external_pbx_field_mappings(
                        self._engine._gathered_context,
                        workflow_configurations.get("external_pbx_field_mappings", []),
                    )
                    # The external PBX pulls the customer off our leg as soon as
                    # the transfer API returns, so the pre-transfer message has
                    # to finish playing before we make that call.
                    if speech is not None:
                        await speech.wait()
                    external_result = await provider.transfer_external_pbx_call(
                        identity=external_pbx_call,
                        destination=destination,
                        field_updates=field_updates,
                        # The PBX gets the organization's own code for a
                        # transfer, resolved through the same mapping the
                        # engine will stamp on the run a few lines below.
                        disposition=self._engine.map_disposition(transfer_disposition),
                    )
                    if external_result is not None:
                        if external_result.get("status") == "success":
                            self._engine._gathered_context[
                                "external_pbx_transferred"
                            ] = True
                            # The PBX drops our media leg within ~100ms of the
                            # transfer API returning, so on_client_disconnected
                            # reaches end_call_with_reason long before the settle
                            # delay below is over. Stamp the disposition now, or
                            # that handler records this completed transfer as a
                            # user hangup.
                            self._engine.set_call_disposition(transfer_disposition)
                            # This success path does not go through
                            # _handle_transfer_result (it owns its own handoff +
                            # teardown), so record transfer_result here. It rides
                            # the same explicit DB write because the PBX drops our
                            # leg before normal teardown would persist it.
                            external_gathered = {
                                "external_pbx_transferred": True,
                                "call_disposition": transfer_disposition,
                                "mapped_call_disposition": self._engine.map_disposition(
                                    transfer_disposition
                                ),
                            }
                            try:
                                external_gathered["transfer_result"] = (
                                    _build_transfer_record(
                                        {
                                            **external_result,
                                            # Force success classification; the
                                            # PBX result carries its own action.
                                            "action": "destination_answered",
                                            "provider": getattr(
                                                provider, "PROVIDER_NAME", None
                                            ),
                                            "destination": destination,
                                            "original_call_sid": workflow_run.gathered_context.get(
                                                "call_id"
                                            ),
                                        }
                                    )
                                )
                            except Exception as record_error:
                                logger.warning(
                                    f"Failed to build external-PBX transfer_result: {record_error}"
                                )
                            await db_client.update_workflow_run(
                                run_id=self._engine._workflow_run_id,
                                gathered_context=external_gathered,
                            )
                            await function_call_params.result_callback(
                                external_result, properties=properties
                            )
                            # Let VICIdial redirect the customer out of its
                            # conference before Dograh tears down the local leg.
                            await asyncio.sleep(_TRANSFER_POST_HANDOFF_DELAY_SECS)
                            await self._engine.end_call_with_reason(
                                EndTaskReason.CALL_TRANSFERRED.value,
                                abort_immediately=True,
                            )
                        else:
                            await self._handle_transfer_result(
                                {
                                    **external_result,
                                    "action": "transfer_failed",
                                    "provider": getattr(
                                        provider, "PROVIDER_NAME", None
                                    ),
                                    "destination": destination,
                                    "original_call_sid": workflow_run.gathered_context.get(
                                        "call_id"
                                    ),
                                },
                                function_call_params,
                                properties,
                            )
                        return

                if not provider.supports_transfers() or not provider.validate_config():
                    validation_error_result = {
                        "status": "failed",
                        "message": "I'm sorry, there's an issue with this call transfer. Please contact support.",
                        "action": "transfer_failed",
                        "reason": "provider_does_not_support_transfer",
                    }
                    await self._handle_transfer_result(
                        validation_error_result, function_call_params, properties
                    )
                    return

                original_call_sid = workflow_run.gathered_context.get("call_id")

                # Generate a unique transfer ID for tracking this transfer
                transfer_id = str(uuid.uuid4())

                # Compute conference name from original call SID
                conference_name = f"transfer-{original_call_sid}"

                # Store initial transfer context in Redis before provider call to avoid race condition
                call_transfer_manager = await get_call_transfer_manager()
                introduction_audio_url = None
                if (
                    config.get("introduction_enabled")
                    and getattr(
                        provider, "supports_transfer_introduction", lambda: False
                    )()
                ):
                    # Finish the caller-facing announcement, then cover the
                    # bounded summary + TTS preparation with hold audio.
                    if speech is not None:
                        await speech.wait()
                    self._engine.set_mute_pipeline(True)
                    preparation_stop = asyncio.Event()
                    preparation_hold = asyncio.create_task(
                        play_audio_loop(
                            stop_event=preparation_stop,
                            sample_rate=(
                                self._engine._audio_config.transport_out_sample_rate
                                if self._engine._audio_config
                                else 8000
                            ),
                            queue_frame=self._engine._transport_output.queue_frame,
                        )
                    )
                    try:
                        introduction_audio_url = await prepare_transfer_introduction(
                            self._engine, config, organization_id
                        )
                    finally:
                        preparation_stop.set()
                        await asyncio.gather(preparation_hold, return_exceptions=True)
                        self._engine.set_mute_pipeline(False)
                    if introduction_audio_url:
                        # A retry must never rejoin a previous transfer attempt.
                        conference_name = f"transfer-{transfer_id}"

                transfer_context = TransferContext(
                    transfer_id=transfer_id,
                    call_sid=None,  # Will be updated after provider response
                    target_number=destination,
                    tool_uuid=tool.tool_uuid,
                    original_call_sid=original_call_sid,
                    conference_name=conference_name,
                    initiated_at=time.time(),
                    workflow_run_id=self._engine._workflow_run_id,
                    introduction_audio_url=introduction_audio_url,
                )
                await call_transfer_manager.store_transfer_context(transfer_context)

                # Mute the pipeline
                self._engine.set_mute_pipeline(True)

                # Initiate transfer via provider with inline TwiML
                try:
                    masked_destination = (
                        f"***{destination[-4:]}" if len(destination) > 4 else "***"
                    )
                    logger.info(
                        "Transfer provider call starting "
                        f"source={resolved_transfer.source} "
                        f"resolution_id={resolved_transfer.resolution_id or ''} "
                        f"destination={masked_destination} timeout={timeout_seconds}"
                    )
                    transfer_options: dict[str, Any] = {}
                    if introduction_audio_url:
                        transfer_options["introduction_audio_url"] = (
                            introduction_audio_url
                        )
                    # Other providers may forward arbitrary kwargs to their carrier.
                    if getattr(provider, "is_managed", False) is True:
                        transfer_options["workflow_run_id"] = (
                            self._engine._workflow_run_id
                        )
                    transfer_result = await provider.transfer_call(
                        destination=destination,
                        transfer_id=transfer_id,
                        conference_name=conference_name,
                        timeout=timeout_seconds,
                        **transfer_options,
                    )
                except Exception as e:
                    logger.error(f"Transfer provider failed: {e}")
                    self._engine.set_mute_pipeline(False)
                    await call_transfer_manager.remove_transfer_context(transfer_id)
                    provider_error_result = {
                        "status": "failed",
                        "message": f"Transfer provider failed: {e}",
                        "action": "transfer_failed",
                        "reason": "provider_error",
                        "provider": getattr(provider, "PROVIDER_NAME", None),
                        "destination": destination,
                        "original_call_sid": original_call_sid,
                        "transfer_id": transfer_id,
                        "initiated_at": transfer_context.initiated_at,
                        # Present when the provider raised a structured error
                        # (e.g. a synchronous Twilio API rejection).
                        "telephony_error_code": getattr(
                            e, "telephony_error_code", None
                        ),
                    }
                    await self._handle_transfer_result(
                        provider_error_result, function_call_params, properties
                    )
                    return

                call_sid = transfer_result.get("call_sid")
                logger.info(f"Transfer call initiated successfully: {call_sid}")

                # Update transfer context with actual call_sid from provider response
                transfer_context.call_sid = call_sid
                await call_transfer_manager.store_transfer_context(transfer_context)

                # The caller may have hung up while transfer_call was still
                # dialing -- before the destination SID was known, so caller_left
                # could not cancel it. If the transfer is already terminal,
                # cancel this freshly-dialed leg now so it does not answer into
                # an empty conference. The wait below then returns that outcome
                # immediately.
                if call_sid and provider.supports_transfer_cleanup():
                    early_result = await call_transfer_manager.get_transfer_result(
                        transfer_id
                    )
                    if (
                        early_result is not None
                        and early_result.type == TransferEventType.TRANSFER_FAILED
                    ):
                        try:
                            await provider.end_transfer_leg(call_sid)
                        except Exception as cancel_error:
                            logger.warning(
                                f"Failed to cancel late-dialed transfer leg: {cancel_error}"
                            )

                # Wait for status callback completion using Redis pub/sub
                logger.info(
                    "Transfer call initiated "
                    f"destination={masked_destination} transfer_id={transfer_id}, "
                    "waiting for completion..."
                )

                # Start hold music during transfer waiting period
                hold_music_stop_event = asyncio.Event()
                hold_music_task = None

                try:
                    # Use audio config for sample rate (set during pipeline setup)
                    sample_rate = (
                        self._engine._audio_config.transport_out_sample_rate
                        if self._engine._audio_config
                        else 8000
                    )

                    logger.info(
                        f"Starting hold music at {sample_rate}Hz while waiting for transfer"
                    )

                    # Start hold music as background task
                    hold_music_task = asyncio.create_task(
                        play_audio_loop(
                            stop_event=hold_music_stop_event,
                            sample_rate=sample_rate,
                            queue_frame=self._engine._transport_output.queue_frame,
                        )
                    )

                    # Wait for transfer completion using Redis pub/sub. With an
                    # introduction, the destination's readiness (and thus our
                    # success signal) is delayed by the clip playback; the ring
                    # timeout does not cover that, so extend the wait -- not the
                    # ring -- so a valid introduction cannot trip the timeout.
                    wait_timeout = timeout_seconds + (
                        _TRANSFER_INTRODUCTION_WAIT_GRACE_SECS
                        if introduction_audio_url
                        else 0
                    )
                    logger.info("Waiting for transfer completion via Redis pub/sub...")
                    transfer_event = (
                        await call_transfer_manager.wait_for_transfer_completion(
                            transfer_id, wait_timeout
                        )
                    )

                except Exception as e:
                    logger.error(f"Error during transfer wait: {e}")
                    transfer_event = None

                finally:
                    # Cleanup hold music and pipeline state
                    # Transfer context cleanup is handled by respective transfer call strategies
                    logger.info(
                        "Transfer wait ended, cleaning up hold music and pipeline state"
                    )
                    hold_music_stop_event.set()
                    if hold_music_task:
                        await hold_music_task
                    self._engine.set_mute_pipeline(False)

                if not transfer_event and introduction_audio_url and call_sid:
                    # Claim the timeout atomically against a concurrent answer.
                    # If the answer won, continue the transfer and keep its leg.
                    transfer_event = await call_transfer_manager.publish_transfer_event(
                        TransferEvent(
                            type=TransferEventType.TRANSFER_FAILED,
                            transfer_id=transfer_id,
                            original_call_sid=original_call_sid,
                            status="failed",
                            action="transfer_failed",
                            reason="timeout",
                        ),
                        only_if_pending=True,
                    )
                    if (
                        transfer_event is None
                        or transfer_event.type != TransferEventType.DESTINATION_ANSWERED
                    ):
                        await provider.end_transfer_leg(call_sid)

                # Handle result (after cleanup)
                if transfer_event:
                    final_result = transfer_event.to_result_dict()
                    # The completion event does not carry the dialed destination,
                    # provider, or initiation time; source them from the handler's
                    # scope / TransferContext so transfer_result is complete.
                    final_result.update(
                        {
                            "provider": getattr(provider, "PROVIDER_NAME", None),
                            "destination": destination,
                            "transfer_call_sid": final_result.get("transfer_call_sid")
                            or call_sid,
                            "transfer_id": transfer_id,
                            "initiated_at": transfer_context.initiated_at,
                        }
                    )
                    await self._handle_transfer_result(
                        final_result,
                        function_call_params,
                        properties,
                        success_disposition=configured_call_disposition,
                    )
                else:
                    logger.error(
                        f"Transfer call timed out or failed after {timeout_seconds} seconds"
                    )
                    timeout_result = {
                        "status": "failed",
                        "message": "I'm sorry, but the call is taking longer than expected to connect. The person might not be available right now. Please try calling back later.",
                        "action": "transfer_failed",
                        "reason": "timeout",
                        "provider": getattr(provider, "PROVIDER_NAME", None),
                        "destination": destination,
                        "transfer_call_sid": call_sid,
                        "original_call_sid": original_call_sid,
                        "transfer_id": transfer_id,
                        "initiated_at": transfer_context.initiated_at,
                    }
                    await self._handle_transfer_result(
                        timeout_result, function_call_params, properties
                    )

            except Exception as e:
                logger.error(
                    f"Transfer call tool '{function_name}' execution failed: {e}"
                )
                self._engine.set_mute_pipeline(False)

                # Handle generic exception with user-friendly message
                exception_result = {
                    "status": "failed",
                    "message": "I'm sorry, but something went wrong while trying to transfer your call. Please try again later or contact support if the problem persists.",
                    "action": "transfer_failed",
                    "reason": "execution_error",
                }

                await self._handle_transfer_result(
                    exception_result, function_call_params, properties
                )

        return transfer_call_handler

    async def _handle_transfer_result(
        self,
        result: dict,
        function_call_params,
        properties,
        success_disposition: str | None = None,
    ):
        """Handle transfer call outcomes from any telephony provider (Twilio, ARI, etc).

        This method is provider-agnostic and processes standardized result dictionaries
        from transfer completion events, validation failures, timeouts, and errors.

        Args:
            result: Standardized result dict with keys: action, status, reason, message
            function_call_params: LLM function call parameters for response callback
            properties: Function call result properties (e.g., run_llm setting)
        """
        action = result.get("action", "")
        status = result.get("status", "")

        logger.info(f"Handling transfer result: action={action}, status={status}")

        # Persist a single, final transfer_result onto gathered_context so the
        # transfer outcome is visible in call details and forwardable via
        # webhook. Every exit path that funnels through here (failure, timeout,
        # provider error, validation, and normal destination-answered success)
        # is covered. The external-PBX success path does not reach this method
        # and records the outcome itself (see transfer_call_handler). Fields a
        # completion event cannot carry (e.g. the SID on a timeout) are sourced
        # upstream from the TransferContext; unknowns stay null, not guessed.
        try:
            self._engine.record_context(
                {"transfer_result": _build_transfer_record(result)}
            )
        except Exception as record_error:
            logger.warning(f"Failed to record transfer_result: {record_error}")

        if action == "destination_answered":
            # Transfer destination answered - proceeding with bridge swap/conference join
            conference_id = result.get("conference_id")
            original_call_sid = result.get("original_call_sid")
            transfer_call_sid = result.get("transfer_call_sid")

            logger.info(
                f"Transfer destination answered! Conference/Bridge: {conference_id}, "
                f"Original: {original_call_sid}, Transfer: {transfer_call_sid}"
            )

            # Inform LLM of success and end the call (no further LLM processing needed)
            response_properties = FunctionCallResultProperties(run_llm=False)
            await function_call_params.result_callback(
                {
                    "status": "transfer_success",
                    "message": "Transfer destination answered - connecting calls",
                    "conference_id": conference_id,
                },
                properties=response_properties,
            )

            # A tool-configured disposition replaces the normal transfer_call
            # fallback only once the destination has actually answered. Stamping
            # it before teardown also prevents final extraction from replacing it.
            if success_disposition:
                self._engine.set_call_disposition(success_disposition)

            # End pipeline - providers complete bridge swap/conference join as final transfer leg
            await self._engine.end_call_with_reason(
                EndTaskReason.TRANSFER_CALL.value, abort_immediately=False
            )

        elif action == "transfer_failed":
            # Transfer failed - let LLM inform user with error details
            reason = result.get("reason", "unknown")
            logger.info(f"Transfer failed ({reason}), informing user via LLM")

            # The caller hung up mid-transfer. Record the abandonment here,
            # while the run is still alive: this handler is unblocked by the
            # published caller_hangup result, which is the one point on Twilio
            # that is both reliable and reached before teardown stamps the
            # mechanical user_hangup. Stamped like the destination-answered
            # disposition so final extraction will not replace it. Other
            # failures (busy, no-answer) are not abandonments; the agent keeps
            # talking.
            if reason == "caller_hangup":
                self._engine.set_call_disposition(CALLER_ABANDONED_DURING_TRANSFER)

            await function_call_params.result_callback(
                {
                    "status": "transfer_failed",
                    "reason": reason,
                    "message": result.get("message") or "Transfer failed",
                }
            )
        else:
            # Unknown action, treat as generic success
            logger.warning(f"Unknown transfer action: {action}, treating as success")
            await function_call_params.result_callback(result)


async def load_tool_schemas(
    organization_id: int,
    tool_uuids: list[str],
    *,
    mcp_sessions=None,
    mcp_tool_filters=None,
) -> list[FunctionSchema]:
    """Load organization-scoped tool declarations for runtime, preview and prewarm."""
    try:
        tools = await db_client.get_tools_by_uuids(tool_uuids, organization_id)

        schemas: list[FunctionSchema] = []
        for tool in tools:
            if tool.category == ToolCategory.CALCULATOR.value:
                # Built-in calculator: return pre-defined schemas
                for tool_def in get_calculator_tools():
                    func = tool_def["function"]
                    schemas.append(
                        get_function_schema(
                            func["name"],
                            func["description"],
                            properties=func["parameters"]["properties"],
                            required=func["parameters"]["required"],
                        )
                    )
                continue

            if tool.category == ToolCategory.MCP.value:
                session = (mcp_sessions or {}).get(tool.tool_uuid)
                if session is None or not session.available:
                    logger.warning(
                        f"MCP tool '{tool.name}' ({tool.tool_uuid}) "
                        f"unavailable; skipping"
                    )
                    continue
                allowed = (
                    None
                    if mcp_tool_filters is None
                    else set(mcp_tool_filters.get(tool.tool_uuid, []))
                )
                schemas.extend(session.function_schemas(allowed))
                continue

            raw_schema = tool_to_function_schema(tool)
            function_name = raw_schema["function"]["name"]

            # Convert to FunctionSchema object for compatibility with update_llm_context
            func_schema = get_function_schema(
                function_name,
                raw_schema["function"]["description"],
                properties=raw_schema["function"]["parameters"].get("properties", {}),
                required=raw_schema["function"]["parameters"].get("required", []),
            )
            schemas.append(func_schema)

        logger.debug(
            f"Loaded {len(schemas)} custom tools for node: {[s.name for s in schemas]}"
        )
        return schemas

    except Exception as e:
        logger.error(f"Failed to fetch custom tools: {e}")
        return []
