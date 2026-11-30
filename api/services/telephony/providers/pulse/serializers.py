"""Pulse (ConnectHub) frame serializer.

Implements the Pulse "WebSocket Audio Stream Integration Specification":

    Server → client
    {"event":"connected"}
    {"event":"start","sequence_number":1,"stream_sid":"…","start":{"stream_sid",
        "call_sid","account_sid","from","to","media_format":{"encoding":
        "audio/x-l16","sample_rate":8000,"bit_rate":16}}}
    {"event":"media","sequence_number":42,"stream_sid":"…","media":{"chunk":40,
        "timestamp":"935","payload":<base64 16-bit PCM, 20 ms / 320 B @ 8 kHz>}}
    {"event":"mark","stream_sid":"…","mark":{"name":"responsePart"}}

    Client → server ("the same message format")
    {"event":"media","stream_sid":"…","sequence_number":3,"media":{"chunk":2,
        "timestamp":"10","payload":"…"}}

There is no ``stop`` event — Pulse closes the socket. Inbound audio is the
Exotel AgentStream dialect, so pipecat's ``ExotelFrameSerializer`` handles
decoding/resampling and this subclass owns the outbound wire format.

Two requirements verified on live calls (Nov 2026):

* **Compact JSON.** Pulse silently drops outbound messages serialized with
  whitespace (``{"event": "media", …}`` — Python's ``json.dumps`` default and
  what pipecat emits). The identical message without spaces plays. Every
  outbound message is therefore dumped with ``separators=(",", ":")``.
* **Our own counters.** ``sequence_number``, ``media.chunk`` and
  ``media.timestamp`` (a string, in ms of audio) are required; they are the
  client's own monotonically increasing counters, not copies of Pulse's.

Extension seams:

* ``InputParams.outbound_media_fields`` / ``outbound_event_fields`` merge
  extra top-level keys into every frame we send.
* ``register_event_handler`` (or overriding ``EVENT_HANDLERS`` in a subclass)
  routes additional inbound events to a handler without touching
  ``deserialize``.
"""

import json
from typing import Any, Awaitable, Callable, Dict, Optional

from loguru import logger
from pipecat.frames.frames import Frame
from pipecat.serializers.exotel import ExotelFrameSerializer

PULSE_SAMPLE_RATE = 8000
_BYTES_PER_SAMPLE = 2

# Handler signature: (serializer, parsed_message) -> Frame | None
EventHandler = Callable[
    ["PulseFrameSerializer", Dict[str, Any]], Awaitable[Optional[Frame]]
]


def compact_json(message: Any) -> str:
    """Serialize without whitespace — Pulse ignores spaced JSON."""
    return json.dumps(message, separators=(",", ":"))


async def _ignore_mark(serializer: "PulseFrameSerializer", message: Dict[str, Any]):
    # Pulse acknowledges played-back audio with mark events. Nothing in the
    # pipeline consumes them today; keep them out of the "unhandled" path.
    return None


async def _ignore_lifecycle(
    serializer: "PulseFrameSerializer", message: Dict[str, Any]
):
    return None


class PulseFrameSerializer(ExotelFrameSerializer):
    """Exotel-compatible decoding with Pulse's outbound wire format."""

    class InputParams(ExotelFrameSerializer.InputParams):
        """Configuration for :class:`PulseFrameSerializer`.

        Parameters:
            exotel_sample_rate: Wire sample rate (Pulse negotiates 8000 Hz).
            outbound_media_fields: Extra top-level keys added to every
                outgoing ``media`` message.
            outbound_event_fields: Extra top-level keys added to every other
                outgoing JSON event (``clear``, transport messages).
        """

        exotel_sample_rate: int = PULSE_SAMPLE_RATE
        outbound_media_fields: Dict[str, Any] = {}
        outbound_event_fields: Dict[str, Any] = {}

    # Events handled here before falling back to the Exotel parser. Subclasses
    # can extend with ``{**PulseFrameSerializer.EVENT_HANDLERS, "x": fn}``.
    EVENT_HANDLERS: Dict[str, EventHandler] = {
        "mark": _ignore_mark,
        "connected": _ignore_lifecycle,
        "start": _ignore_lifecycle,
        "stop": _ignore_lifecycle,
    }

    def __init__(
        self,
        stream_sid: str,
        call_sid: Optional[str] = None,
        params: Optional["PulseFrameSerializer.InputParams"] = None,
    ):
        params = params or PulseFrameSerializer.InputParams()
        super().__init__(stream_sid=stream_sid, call_sid=call_sid, params=params)
        self._params: PulseFrameSerializer.InputParams = params
        self._event_handlers: Dict[str, EventHandler] = dict(self.EVENT_HANDLERS)
        # Outbound counters (ours, per the spec): +1 per media message, and
        # timestamp advances by the milliseconds of audio already sent.
        self._out_sequence_number = 1
        self._out_chunk = 1
        self._out_timestamp_ms = 0

    @property
    def stream_sid(self) -> str:
        return self._stream_sid

    @property
    def call_sid(self) -> Optional[str]:
        return self._call_sid

    def register_event_handler(self, event: str, handler: EventHandler) -> None:
        """Route an inbound Pulse event to ``handler`` for this instance."""
        self._event_handlers[event] = handler

    def _extra_fields_for(self, event: Optional[str]) -> Dict[str, Any]:
        if event == "media":
            return self._params.outbound_media_fields
        return self._params.outbound_event_fields

    def _next_media_message(self, payload: str, audio_bytes: int) -> Dict[str, Any]:
        message = {
            "event": "media",
            "stream_sid": self._stream_sid,
            "sequence_number": self._out_sequence_number,
            "media": {
                "chunk": self._out_chunk,
                "timestamp": str(self._out_timestamp_ms),
                "payload": payload,
            },
        }
        self._out_sequence_number += 1
        self._out_chunk += 1
        self._out_timestamp_ms += (
            audio_bytes * 1000 // (_BYTES_PER_SAMPLE * self._params.exotel_sample_rate)
        )
        return message

    async def serialize(self, frame: Frame) -> str | bytes | None:
        data = await super().serialize(frame)
        if not isinstance(data, str):
            return data
        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            return data
        if not isinstance(message, dict):
            return compact_json(message)

        event = message.get("event")
        if event == "media":
            payload = (message.get("media") or {}).get("payload", "")
            audio_bytes = len(payload) * 3 // 4 - payload.count("=")
            message = self._next_media_message(payload, audio_bytes)
        extra = self._extra_fields_for(event)
        if extra:
            # Wire keys keep their position and value; extras go after them.
            message = {
                **message,
                **{k: v for k, v in extra.items() if k not in message},
            }
        return compact_json(message)

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, (bytes, bytearray)):
            # Pulse sends text frames only; ignore stray binary.
            return None
        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            logger.warning(f"Pulse: failed to parse websocket message: {data[:200]}")
            return None
        if not isinstance(message, dict):
            return None

        handler = self._event_handlers.get(message.get("event"))
        if handler is not None:
            return await handler(self, message)
        return await super().deserialize(data)


__all__ = ["PULSE_SAMPLE_RATE", "EventHandler", "PulseFrameSerializer", "compact_json"]
