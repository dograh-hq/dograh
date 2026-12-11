"""Gnani Vachana (Timbre) streaming TTS service.

Speaks the wire protocol documented at
https://docs.gnani.ai/api/TTS/tts-websocket using only ``websockets``. Do not
add the ``pipecat-gnani`` plugin as a dependency; keep protocol fixes here.

The endpoint serves one request at a time per socket and has no cancel
message, so an interruption reconnects (``InterruptibleTTSService``).
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from websockets.protocol import State

from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame, TTSStoppedFrame
from pipecat.processors.frame_processor import FrameProcessorSetup
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import InterruptibleTTSService
from pipecat.transcriptions.language import Language
from pipecat.utils.tracing.service_decorators import traced_tts

GNANI_TTS_URL = "wss://api.vachana.ai/api/v1/tts"

# The endpoint rejects longer text with an error message.
MAX_TEXT_CHARS = 2048


@dataclass
class GnaniTTSSettings(TTSSettings):
    """Settings for :class:`GnaniTTSService`.

    ``model``, ``voice`` and ``language`` are sent with every request, so a
    change applies to the next utterance without reconnecting.
    """


class GnaniTTSService(InterruptibleTTSService):
    """Gnani Timbre streaming text-to-speech over WebSocket."""

    Settings = GnaniTTSSettings
    _settings: Settings

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = GNANI_TTS_URL,
        sample_rate: int | None = None,
        settings: Settings | None = None,
        **kwargs,
    ):
        """Initialize the Gnani TTS service.

        Args:
            api_key: Gnani API key.
            base_url: Realtime TTS websocket endpoint.
            sample_rate: Output sample rate in Hz. Gnani accepts 8000, 16000,
                22050, 24000, 44100 and 48000.
            settings: Model, voice and language.
            **kwargs: Additional arguments passed to :class:`InterruptibleTTSService`.
        """
        default_settings = self.Settings(
            model="timbre-v3.0", voice="Shivani", language="hi-IN"
        )
        if settings is not None:
            default_settings.apply_update(settings)

        super().__init__(
            push_stop_frames=True,
            stop_frame_timeout_s=1.0,
            push_start_frame=True,
            pause_frame_processing=True,
            sample_rate=sample_rate,
            settings=default_settings,
            **kwargs,
        )

        self._api_key = api_key
        self._base_url = base_url
        self._receive_task = None
        # Audio chunks are not aligned to 16-bit samples, so an odd trailing
        # byte is carried into the next chunk.
        self._pending_byte = b""

    def can_generate_metrics(self) -> bool:
        """Check if this service can generate processing metrics."""
        return True

    def language_to_service_language(self, language: Language) -> str:
        """Convert a Language enum to the ``language`` code Gnani expects."""
        return language.value

    async def setup(self, setup: FrameProcessorSetup):
        """Set up the service and connect the websocket."""
        await super().setup(setup)
        await self._connect()

    async def flush_audio(self, context_id: str | None = None):
        """Nothing to flush: each request is synthesized as soon as it is sent."""

    async def _connect(self):
        await super()._connect()
        await self._connect_websocket()
        if self._websocket and not self._receive_task:
            self._receive_task = self.create_task(
                self._receive_task_handler(self._report_error)
            )

    async def _disconnect(self):
        await super()._disconnect()
        if self._receive_task:
            await self.cancel_task(self._receive_task)
            self._receive_task = None
        await self._disconnect_websocket()

    async def _connect_websocket(self):
        try:
            if self._websocket and self._websocket.state is State.OPEN:
                return
            self._pending_byte = b""
            logger.debug(f"Connecting to Gnani TTS: {urlparse(self._base_url).netloc}")
            self._websocket = await self._websocket_connect(
                self._base_url, additional_headers={"X-API-Key-ID": self._api_key}
            )
            await self._call_event_handler("on_connected")
        except Exception as e:
            self._websocket = None
            await self.push_error(
                error_msg=f"Unable to connect to Gnani TTS: {e}", exception=e
            )
            await self._call_event_handler("on_connection_error", str(e))

    async def _disconnect_websocket(self):
        try:
            await self.stop_all_metrics()
            if self._websocket:
                await self._websocket.close()
        except Exception as e:
            await self.push_error(
                error_msg=f"Error closing Gnani TTS websocket: {e}", exception=e
            )
        finally:
            self._websocket = None
            await self._call_event_handler("on_disconnected")

    async def _receive_messages(self):
        if not self._websocket:
            return
        async for message in self._websocket:
            if isinstance(message, str):
                await self._process_message(message)

    async def _process_message(self, message: str):
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            logger.warning(f"{self} received non-JSON Gnani message")
            return

        message_type = data.get("type")
        if message_type == "audio":
            await self._handle_audio(data.get("data") or {})
        elif message_type == "error":
            await self.stop_all_metrics()
            await self.push_error(error_msg=f"Gnani TTS error: {data.get('message')}")
        else:
            # `start` and the two `complete` messages carry no audio; the
            # context closes when the audio goes idle.
            logger.trace(f"{self} Gnani TTS message: {message_type}")

    async def _handle_audio(self, chunk: dict[str, Any]):
        encoded = chunk.get("audio")
        context_id = self.get_active_audio_context_id()
        if not encoded or not context_id:
            return
        audio = self._pending_byte + base64.b64decode(encoded)
        if len(audio) % 2:
            audio, self._pending_byte = audio[:-1], audio[-1:]
        else:
            self._pending_byte = b""
        if not audio:
            return
        await self.stop_ttfb_metrics()
        await self.append_to_audio_context(
            context_id,
            TTSAudioRawFrame(audio, self.sample_rate, 1, context_id=context_id),
        )

    def _request(self, text: str) -> dict[str, Any]:
        return {
            "text": text,
            "voice": self._settings.voice,
            "model": self._settings.model,
            "language": self._settings.language,
            "speed": 1.0,
            "audio_config": {
                "sample_rate": self.sample_rate,
                "encoding": "linear_pcm",
                "container": "raw",
            },
        }

    @traced_tts
    async def run_tts(
        self, text: str, context_id: str
    ) -> AsyncGenerator[Frame | None, None]:
        """Send text to Gnani; audio arrives on the receive task.

        Args:
            text: The text to synthesize.
            context_id: Unique identifier for this TTS context.
        """
        try:
            if not self._websocket or self._websocket.state is State.CLOSED:
                await self._connect()
            for start in range(0, len(text), MAX_TEXT_CHARS):
                await self._websocket.send(
                    json.dumps(self._request(text[start : start + MAX_TEXT_CHARS]))
                )
            await self.start_tts_usage_metrics(text)
            yield None
        except Exception as e:
            yield ErrorFrame(error=f"Gnani TTS error: {e}")
            yield TTSStoppedFrame(context_id=context_id)
            await self._disconnect()
            await self._connect()
