"""Opt-in WebRTC trial for workflows using Dograh-managed voice services."""

import json
import os
from urllib.parse import urlsplit, urlunsplit

from pipecat.frames.frames import BotStartedSpeakingFrame, BotStoppedSpeakingFrame
from pipecat.services.openai.realtime.events import (
    AudioConfiguration,
    AudioOutput,
    SessionProperties,
)

from api.constants import MPS_API_URL
from api.services.pipecat.realtime.openai_realtime import DograhOpenAIRealtimeLLMService
from api.services.pipecat.service_factory import (
    _stt_configurable_settings,
    dograh_stt_uses_flux_language,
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

    async def _auth_headers(self):
        return {
            **await super()._auth_headers(),
            "X-Dograh-Run": json.dumps(self.run_metadata),
            "X-Dograh-Voice": json.dumps(self.voice_options),
        }
