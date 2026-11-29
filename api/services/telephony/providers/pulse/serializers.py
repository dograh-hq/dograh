"""Pulse (ConnectHub) frame serializer.

Pulse's media websocket speaks the Exotel AgentStream dialect, verified
against a live call:

    {"event": "connected"}
    {"event": "start", "stream_sid": "...", "start": {"stream_sid", "call_sid",
        "from", "to", "custom_parameters", "media_format": {"encoding":
        "audio/x-l16", "sample_rate": 8000, "bit_rate": 16}}}
    {"event": "media", "stream_sid": "...", "media": {"chunk", "timestamp",
        "payload": <base64 16-bit PCM, 20 ms / 320 bytes at 8 kHz>}}
    {"event": "mark", "stream_sid": "...", "mark": {"name": "responsePart"}}

There is no ``stop`` event — Pulse closes the socket. Barge-in uses
``clear``, and inbound parsing is plain Exotel, so pipecat's
``ExotelFrameSerializer`` does the audio work.

Outbound audio is where Pulse differs, verified with live test calls: Pulse
silently drops a ``media`` frame unless it carries Pulse's *current*
``sequence_number`` / ``media.chunk`` / ``media.timestamp`` (the values on the
most recent inbound frame) in Pulse's own key order. Self-numbered frames,
frames without those fields (Exotel's default shape) and binary frames are
all discarded, while a frame stamped like an inbound one plays and is
acknowledged with a ``mark``. So outbound audio is re-stamped here
(``stamp_live_counters``, on by default).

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

# Handler signature: (serializer, parsed_message) -> Frame | None
EventHandler = Callable[
    ["PulseFrameSerializer", Dict[str, Any]], Awaitable[Optional[Frame]]
]


async def _ignore_mark(serializer: "PulseFrameSerializer", message: Dict[str, Any]):
    # Pulse acknowledges played-back audio with mark events. Nothing in the
    # pipeline consumes them today; keep them out of the "unhandled" path.
    return None


async def _ignore_lifecycle(
    serializer: "PulseFrameSerializer", message: Dict[str, Any]
):
    return None


class PulseFrameSerializer(ExotelFrameSerializer):
    """Exotel-compatible serializer with Pulse-specific extension points."""

    class InputParams(ExotelFrameSerializer.InputParams):
        """Configuration for :class:`PulseFrameSerializer`.

        Parameters:
            exotel_sample_rate: Wire sample rate (Pulse negotiates 8000 Hz).
            outbound_media_fields: Extra top-level keys added to every
                outgoing ``media`` message.
            outbound_event_fields: Extra top-level keys added to every other
                outgoing JSON event (``clear``, transport messages).
            stamp_live_counters: Stamp outgoing audio with the counters from
                Pulse's latest inbound frame (required for Pulse to play it).
        """

        exotel_sample_rate: int = PULSE_SAMPLE_RATE
        outbound_media_fields: Dict[str, Any] = {}
        outbound_event_fields: Dict[str, Any] = {}
        stamp_live_counters: bool = True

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
        # Counters from Pulse's most recent inbound media frame, echoed onto
        # outbound audio. Kept in Pulse's wire types (timestamp is a string).
        self._live_sequence_number: Any = 0
        self._live_chunk: Any = 0
        self._live_timestamp: Any = "0"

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

    def _track_live_counters(self, message: Dict[str, Any]) -> None:
        media = message.get("media") or {}
        if "sequence_number" in message:
            self._live_sequence_number = message["sequence_number"]
        if "chunk" in media:
            self._live_chunk = media["chunk"]
        if "timestamp" in media:
            self._live_timestamp = media["timestamp"]

    def _pulse_media_message(self, payload: str) -> Dict[str, Any]:
        """An outbound media frame shaped exactly like Pulse's inbound ones."""
        if not self._params.stamp_live_counters:
            return {
                "event": "media",
                "stream_sid": self._stream_sid,
                "media": {"payload": payload},
            }
        return {
            "event": "media",
            "sequence_number": self._live_sequence_number,
            "stream_sid": self._stream_sid,
            "media": {
                "chunk": self._live_chunk,
                "timestamp": self._live_timestamp,
                "payload": payload,
            },
        }

    async def serialize(self, frame: Frame) -> str | bytes | None:
        data = await super().serialize(frame)
        if not isinstance(data, str):
            return data
        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            return data
        if not isinstance(message, dict):
            return data

        event = message.get("event")
        if event == "media":
            payload = (message.get("media") or {}).get("payload", "")
            message = self._pulse_media_message(payload)
        extra = self._extra_fields_for(event)
        if extra:
            # Wire keys keep their position and value; extras go after them.
            message = {
                **message,
                **{k: v for k, v in extra.items() if k not in message},
            }
        return json.dumps(message)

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

        if message.get("event") == "media":
            self._track_live_counters(message)
        handler = self._event_handlers.get(message.get("event"))
        if handler is not None:
            return await handler(self, message)
        return await super().deserialize(data)


__all__ = ["PULSE_SAMPLE_RATE", "EventHandler", "PulseFrameSerializer"]
