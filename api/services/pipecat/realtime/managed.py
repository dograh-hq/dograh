"""Opt-in WebRTC trial for workflows using Dograh-managed voice services."""

import json
import os
from urllib.parse import urlsplit, urlunsplit

from loguru import logger
from opentelemetry import trace

from api.constants import MPS_API_URL
from api.services.pipecat.realtime.openai_realtime import DograhOpenAIRealtimeLLMService
from api.services.pipecat.service_factory import (
    _stt_configurable_settings,
    dograh_stt_uses_flux_language,
)
from pipecat.frames.frames import BotStartedSpeakingFrame, BotStoppedSpeakingFrame
from pipecat.services.openai.realtime.events import (
    AudioConfiguration,
    AudioOutput,
    SessionProperties,
)
from pipecat.utils.tracing.langfuse_helpers import (
    mark_trace_public,
    set_stt_output_attributes,
    set_tts_input_attributes,
)


def use_managed_voice_demo(config, workflow_name, definition):
    if os.getenv("DOGRAH_MPS_REALTIME_DEMO") != "1" or not workflow_name.startswith(
        "MPS Demo"
    ):
        return False
    if config.is_realtime or not all(
        getattr(getattr(config, role, None), "provider", None) == "dograh"
        for role in ("stt", "llm", "tts")
    ):
        return False
    # One authenticated socket can represent all three roles only when their
    # managed credentials belong to the same selection.
    if not (
        config.stt.get_all_api_keys()
        == config.llm.get_all_api_keys()
        == config.tts.get_all_api_keys()
    ):
        return False
    settings = definition.workflow_configurations or {}
    nodes = [
        node.get("data") or {} for node in definition.workflow_json.get("nodes", [])
    ]
    return (
        dograh_stt_uses_flux_language(config.stt.language)
        and not (settings.get("voicemail_detection") or {}).get("enabled")
        and not settings.get("context_compaction_enabled")
        and not any(
            node.get("pre_call_fetch_url")
            or node.get("tool_uuids")
            or "RECORDING_ID:" in (node.get("prompt") or "")
            for node in nodes
        )
    )


class ManagedVoiceDemoService(DograhOpenAIRealtimeLLMService):
    def __init__(self, config, correlation_id, *, keyterms, min_words):
        origin = urlsplit(MPS_API_URL)
        base_url = urlunsplit(
            (
                "wss" if origin.scheme == "https" else "ws",
                origin.netloc,
                origin.path.rstrip("/") + "/api/v1/realtime/stream",
                "",
                "",
            )
        )
        self._trace_responses = {}
        self.run_metadata = (
            {"correlation_id": correlation_id, "mps_billing_version": "2"}
            if correlation_id
            else {}
        )
        self.voice_options = dict(
            voice=config.tts.voice,
            speed=config.tts.speed,
            tier=config.llm.model,
            temperature=config.llm.temperature,
            languages=_stt_configurable_settings(config.stt).get("language_hints", []),
            keyterms=keyterms or [],
            min_words=min_words,
        )
        super().__init__(
            api_key=config.llm.api_key,
            base_url=base_url,
            settings=self.Settings(
                model="dograh-managed",
                session_properties=SessionProperties(
                    audio=AudioConfiguration(output=AudioOutput(voice=config.tts.voice))
                ),
            ),
        )

    async def process_frame(self, frame, direction):
        if isinstance(frame, (BotStartedSpeakingFrame, BotStoppedSpeakingFrame)):
            await self._ws_send(
                {
                    "type": "dograh.playback",
                    "speaking": isinstance(frame, BotStartedSpeakingFrame),
                }
            )
        await super().process_frame(frame, direction)

    def _trace_parent(self):
        context = self._tracing_context
        return (
            (context.get_turn_context() or context.get_conversation_context())
            if context
            else None
        )

    async def _handle_evt_response_created(self, evt):
        await super()._handle_evt_response_created(evt)
        if self._tracing_enabled and not self._is_stale_response(evt.response.id):
            # The pinned realtime decorator creates this span on the response
            # start frame. Enrich that exact generation so tool-only replies,
            # cancellations and usage stay paired without double counting.
            state = getattr(self, "_realtime_llm_trace_state", None)
            reply = getattr(state, "reply", None)
            name = self._context.get_otel_span_name() if self._context else None
            self._trace_responses[evt.response.id] = (
                self._trace_parent(),
                reply.span if reply else None,
                name or "llm_response",
            )

    async def _handle_evt_response_done(self, evt):
        try:
            await super()._handle_evt_response_done(evt)
        finally:
            self._trace_responses.pop(evt.response.id, None)

    def _handle_unknown_server_event(self, message):
        if not self._tracing_enabled:
            return
        try:
            event = json.loads(message)
            if event.get("type") == "dograh.trace.stage":
                self._record_stage(event)
        except Exception as exc:
            # A bad diagnostic must never interrupt an audio call.
            logger.warning("Skipped managed voice trace event ({})", type(exc).__name__)

    def _record_stage(self, event):
        stage = event["stage"]
        binding = self._trace_responses.get(event.get("response_id"))
        if stage == "stt":
            parent = self._trace_parent()
        elif binding:
            parent = binding[0]
        else:
            return
        if not parent:
            return
        start, end = event["start_ns"], event["end_ns"]
        if stage == "llm":
            _, span, name = binding
            if span is None or not span.is_recording():
                return
            span.update_name(name.replace(" ", "-").lower()[:20])
            span.set_attribute("langfuse.observation.input", event["input"])
            span.set_attribute("langfuse.observation.output", event["output"])
            span.set_attribute("gen_ai.response.model", event["model"])
            span.set_attribute("langfuse.observation.model.name", event["model"])
            if event.get("first_chunk_ns"):
                span.set_attribute(
                    "mps.llm.time_to_first_token_ms",
                    (event["first_chunk_ns"] - start) / 1e6,
                )
            if event.get("last_chunk_ns"):
                span.set_attribute(
                    "mps.llm.stream_elapsed_ms", (event["last_chunk_ns"] - start) / 1e6
                )
            return
        if stage not in ("stt", "tts"):
            return
        span = trace.get_tracer(__name__).start_span(
            stage, context=parent, start_time=start
        )
        try:
            mark_trace_public(span)
            span.set_attribute("langfuse.observation.type", "generation")
            span.set_attribute("gen_ai.request.model", event["model"])
            if stage == "stt":
                set_stt_output_attributes(span, event["output"])
            else:
                set_tts_input_attributes(span, event["input"])
                span.set_attribute("mps.tts.completed", event["completed"])
                if event.get("first_chunk_ns"):
                    span.set_attribute(
                        "metrics.ttfb", (event["first_chunk_ns"] - start) / 1e9
                    )
        finally:
            span.end(end_time=max(start, end))

    async def _auth_headers(self):
        return {
            **await super()._auth_headers(),
            "X-Dograh-Run": json.dumps(self.run_metadata),
            "X-Dograh-Voice": json.dumps(
                {**self.voice_options, "stage_traces": self._tracing_enabled}
            ),
        }
