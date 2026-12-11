"""Gnani Vachana (Prisma) streaming STT service.

Speaks the wire protocol documented at
https://docs.gnani.ai/api/STT/stt-websocket using only ``websockets``. Do not
add the ``pipecat-gnani`` plugin as a dependency; keep protocol fixes here.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from websockets.exceptions import ConnectionClosedError
from websockets.protocol import State

from pipecat.frames.frames import Frame, VADUserStoppedSpeakingFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessorSetup
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import WebsocketSTTService
from pipecat.services.websocket_service import ReportErrorCallback
from pipecat.transcriptions.language import Language
from pipecat.utils.errors import ErrorCategory
from pipecat.utils.tracing.service_decorators import traced_stt

GNANI_STT_URL = "wss://api.vachana.ai/stt/v3/stream"

# Sample rates the endpoint accepts. Audio at any other rate is resampled to
# the default before it is sent.
SUPPORTED_SAMPLE_RATES = (8000, 16000, 44100, 48000)
DEFAULT_SAMPLE_RATE = 16000

# The server expects 1,024-byte PCM16 frames.
AUDIO_CHUNK_BYTES = 1024

# Idle time without a speech segment after which the server ends the session.
# Set to the maximum so a quiet caller does not drop the connection.
IDLE_TIMEOUT_SECS = 900

# P99 delay from speech end to the final transcript when a ``commit`` is sent.
GNANI_TTFS_P99 = 0.6

# The server closes the socket with this code when a handshake header such as
# the language or model is rejected.
_REJECTED_SETTINGS_CLOSE_CODE = 1008


@dataclass
class GnaniSTTSettings(STTSettings):
    """Settings for :class:`GnaniSTTService`.

    Both fields are connection headers. A language change is sent to the open
    session; a model change reconnects.
    """


class GnaniSTTService(WebsocketSTTService):
    """Gnani Prisma streaming speech-to-text over WebSocket.

    Streams raw PCM to Gnani, whose server VAD emits one final transcript per
    speech segment. When the pipeline's VAD reports the end of the user's turn,
    a ``commit`` is sent so the final transcript arrives without waiting for
    the server's silence window.
    """

    Settings = GnaniSTTSettings
    _settings: Settings

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = GNANI_STT_URL,
        sample_rate: int | None = None,
        settings: Settings | None = None,
        ttfs_p99_latency: float | None = GNANI_TTFS_P99,
        **kwargs,
    ):
        """Initialize the Gnani STT service.

        Args:
            api_key: Gnani API key.
            base_url: Realtime STT websocket endpoint.
            sample_rate: Input sample rate. ``None`` adopts the pipeline's rate.
            settings: Model and language.
            ttfs_p99_latency: P99 latency from speech end to final transcript in seconds.
            **kwargs: Additional arguments passed to :class:`WebsocketSTTService`.
        """
        default_settings = self.Settings(model="prisma-v2.5", language="hi-IN")
        if settings is not None:
            default_settings.apply_update(settings)

        super().__init__(
            sample_rate=sample_rate,
            settings=default_settings,
            ttfs_p99_latency=ttfs_p99_latency,
            **kwargs,
        )

        self._api_key = api_key
        self._base_url = base_url
        self._audio_buffer = bytearray()
        self._receive_task = None

    def can_generate_metrics(self) -> bool:
        """Check if this service can generate processing and usage metrics."""
        return True

    @property
    def send_sample_rate(self) -> int:
        """Sample rate audio is sent at, resampled when Gnani does not accept the input rate."""
        if self.sample_rate in SUPPORTED_SAMPLE_RATES:
            return self.sample_rate
        return DEFAULT_SAMPLE_RATE

    def language_to_service_language(self, language: Language) -> str:
        """Convert a Language enum to the ``language_code`` Gnani expects."""
        return language.value

    async def setup(self, setup: FrameProcessorSetup):
        """Set up the service and connect the websocket."""
        await super().setup(setup)
        await self._connect()

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        """Commit the open utterance when the pipeline's VAD ends the user's turn."""
        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            await self._commit()

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        """Send audio to Gnani in 1,024-byte frames; transcripts arrive on the receive task."""
        if audio and self._is_websocket_open():
            self._audio_buffer.extend(audio)
            while len(self._audio_buffer) >= AUDIO_CHUNK_BYTES:
                chunk = bytes(self._audio_buffer[:AUDIO_CHUNK_BYTES])
                del self._audio_buffer[:AUDIO_CHUNK_BYTES]
                try:
                    await self._websocket.send(chunk)
                except Exception as e:
                    await self.push_error(
                        error_msg=f"Gnani STT send failed: {e}", exception=e
                    )
                    break
        yield None

    async def _update_settings(self, delta: STTSettings) -> dict[str, Any]:
        """Apply a settings delta: a model change reconnects, a language change is sent live."""
        changed = await super()._update_settings(delta)
        if "model" in changed:
            await self._request_reconnect()
        elif "language" in changed:
            await self._send_json(
                {"type": "update_settings", "language_code": self._settings.language}
            )
        return changed

    async def _commit(self):
        """Flush buffered audio and ask Gnani to finalize the open utterance."""
        if not self._is_websocket_open():
            return
        if self._audio_buffer:
            padding = bytes(AUDIO_CHUNK_BYTES - len(self._audio_buffer))
            chunk = bytes(self._audio_buffer) + padding
            self._audio_buffer.clear()
            try:
                await self._websocket.send(chunk)
            except Exception as e:
                await self.push_error(
                    error_msg=f"Gnani STT send failed: {e}", exception=e
                )
                return
        if await self._send_json({"type": "commit"}):
            self.request_finalize()

    def _is_websocket_open(self) -> bool:
        return self._websocket is not None and self._websocket.state is State.OPEN

    async def _send_json(self, payload: dict[str, Any]) -> bool:
        if not self._is_websocket_open():
            return False
        try:
            await self._websocket.send(json.dumps(payload))
        except Exception as e:
            await self.push_error(error_msg=f"Gnani STT send failed: {e}", exception=e)
            return False
        return True

    def _handshake_headers(self) -> dict[str, str]:
        return {
            "x-api-key-id": self._api_key,
            "language_code": str(self._settings.language),
            "model": str(self._settings.model),
            "x-sample-rate": str(self.send_sample_rate),
            "format": "transcribe",
            "x-idle-timeout-sec": str(IDLE_TIMEOUT_SECS),
        }

    async def _connect(self):
        await super()._connect()
        await self._connect_websocket()
        if not self._receive_task:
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
            if self._is_websocket_open():
                return
            self._audio_buffer.clear()
            logger.debug(f"Connecting to Gnani STT: {urlparse(self._base_url).netloc}")
            self._websocket = await self._websocket_connect(
                self._base_url, additional_headers=self._handshake_headers()
            )
            await self._call_event_handler("on_connected")
        except Exception as e:
            self._websocket = None
            await self.push_error(
                error_msg=f"Unable to connect to Gnani STT: {e}", exception=e
            )
            await self._call_event_handler("on_connection_error", str(e))

    async def _disconnect_websocket(self):
        try:
            if self._websocket:
                await self._websocket.close()
        except Exception as e:
            await self.push_error(
                error_msg=f"Error closing Gnani STT websocket: {e}", exception=e
            )
        finally:
            self._websocket = None
            self._audio_buffer.clear()
            await self._call_event_handler("on_disconnected")

    async def _receive_task_handler(self, report_error: ReportErrorCallback):
        """Mark the service unusable once the receive loop gives up."""
        await super()._receive_task_handler(report_error)
        if not self._disconnecting:
            await self.set_usable(False)

    async def _receive_messages(self):
        if not self._websocket:
            raise Exception("Websocket not connected")
        try:
            async for message in self._websocket:
                await self._process_message(message)
        except ConnectionClosedError as e:
            if e.rcvd is not None and e.rcvd.code == _REJECTED_SETTINGS_CLOSE_CODE:
                await self.push_error(
                    error_msg=f"Gnani STT rejected the connection settings: {e.rcvd.reason}",
                    exception=e,
                    category=ErrorCategory.INVALID_REQUEST,
                )
            raise

    async def _process_message(self, message: str | bytes):
        if not isinstance(message, str):
            return
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            logger.warning(f"{self} received non-JSON Gnani message")
            return

        message_type = data.get("type")
        if message_type in ("transcript", "final_transcript"):
            await self._handle_transcript(data)
        elif message_type == "error":
            await self.push_error(error_msg=f"Gnani STT error: {data.get('message')}")
        elif message_type == "session_end":
            logger.debug(f"{self} Gnani session ended: {data.get('reason')}")
        else:
            logger.trace(f"{self} unhandled Gnani STT message: {message_type}")

    async def _handle_transcript(self, data: dict[str, Any]):
        text = (data.get("text") or "").strip()
        # Report usage before the transcription frame so tracing can attach it
        # to the STT span the frame closes. An empty final still consumed audio.
        await self.emit_stt_usage_metrics()
        self.confirm_finalize()
        if not text:
            await self._push_transcription_finalized()
            return
        language = self._frame_language(data.get("detected_language_code"))
        await self._push_transcription_runs(
            self._diarized_runs(text, None), language=language, result=data
        )
        await self._trace_transcription(text, True, language)

    def _frame_language(self, detected: str | None) -> Language | None:
        code = detected or self._settings.language
        try:
            return Language(code)
        except ValueError:
            return None

    @traced_stt
    async def _trace_transcription(
        self, transcript: str, is_final: bool, language: Language | None = None
    ):
        """Record transcription event for tracing."""
        pass
