"""Tests for PulseFrameSerializer (Exotel-compatible wire format)."""

import base64
import json
from types import SimpleNamespace

from pipecat.frames.frames import (
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    TextFrame,
)

from api.services.telephony.providers.pulse.serializers import PulseFrameSerializer

PCM_20MS = b"\x08\x00\xf8\xff" * 80  # 320 bytes of 8 kHz s16le


async def _serializer(**params) -> PulseFrameSerializer:
    s = PulseFrameSerializer(
        stream_sid="sid-1",
        call_sid="call-1",
        params=PulseFrameSerializer.InputParams(sample_rate=8000, **params),
    )
    # setup() only reads the pipeline input rate.
    await s.setup(SimpleNamespace(audio_in_sample_rate=8000))
    return s


def _media(payload: bytes) -> str:
    return json.dumps(
        {
            "event": "media",
            "sequence_number": 42,
            "stream_sid": "sid-1",
            "media": {
                "chunk": 40,
                "timestamp": "935",
                "payload": base64.b64encode(payload).decode(),
            },
        }
    )


async def test_media_deserializes_to_input_audio():
    s = await _serializer()
    frame = await s.deserialize(_media(PCM_20MS))
    assert isinstance(frame, InputAudioRawFrame)
    assert frame.sample_rate == 8000
    assert frame.num_channels == 1


async def test_mark_and_lifecycle_events_are_ignored():
    s = await _serializer()
    for event in (
        {"event": "mark", "stream_sid": "sid-1", "mark": {"name": "responsePart"}},
        {"event": "connected"},
        {"event": "start", "start": {}},
    ):
        assert await s.deserialize(json.dumps(event)) is None


async def test_binary_and_garbage_are_ignored():
    s = await _serializer()
    assert await s.deserialize(b"\x00\x01") is None
    assert await s.deserialize("not json") is None


async def test_outbound_audio_matches_pulse_media_shape():
    s = await _serializer()
    out = await s.serialize(
        OutputAudioRawFrame(audio=PCM_20MS, sample_rate=8000, num_channels=1)
    )
    msg = json.loads(out)
    assert msg["event"] == "media"
    assert msg["stream_sid"] == "sid-1"
    assert base64.b64decode(msg["media"]["payload"])


def _out():
    return OutputAudioRawFrame(audio=PCM_20MS, sample_rate=8000, num_channels=1)


async def test_outbound_media_is_compact_json_per_spec():
    """Pulse silently drops whitespace-separated JSON; compact JSON plays."""
    s = await _serializer()
    out = await s.serialize(_out())
    assert " " not in out
    msg = json.loads(out)
    assert list(msg) == ["event", "stream_sid", "sequence_number", "media"]
    assert list(msg["media"]) == ["chunk", "timestamp", "payload"]
    assert out.startswith('{"event":"media","stream_sid":"sid-1","sequence_number":1,')


async def test_outbound_counters_are_our_own_and_advance():
    s = await _serializer()
    # Inbound Pulse counters must not leak into outbound numbering.
    inbound = json.loads(_media(PCM_20MS))
    inbound["sequence_number"] = 937
    inbound["media"].update({"chunk": 935, "timestamp": "18835"})
    await s.deserialize(json.dumps(inbound))

    msgs = [json.loads(await s.serialize(_out())) for _ in range(3)]
    assert [m["sequence_number"] for m in msgs] == [1, 2, 3]
    assert [m["media"]["chunk"] for m in msgs] == [1, 2, 3]
    # timestamp is a string, advancing by the 20 ms of audio in each frame
    assert [m["media"]["timestamp"] for m in msgs] == ["0", "20", "40"]


async def test_clear_is_compact_and_does_not_advance_counters():
    s = await _serializer()
    await s.serialize(_out())
    clear = await s.serialize(InterruptionFrame())
    assert clear == '{"event":"clear","stream_sid":"sid-1"}'
    nxt = json.loads(await s.serialize(_out()))
    assert nxt["sequence_number"] == 2


async def test_interruption_sends_clear():
    s = await _serializer()
    assert json.loads(await s.serialize(InterruptionFrame())) == {
        "event": "clear",
        "stream_sid": "sid-1",
    }


async def test_extra_outbound_fields_are_merged_without_overriding_wire_keys():
    s = await _serializer(
        outbound_media_fields={"call_sid": "call-1", "event": "hijack"},
        outbound_event_fields={"call_sid": "call-1"},
    )
    media = json.loads(
        await s.serialize(
            OutputAudioRawFrame(audio=PCM_20MS, sample_rate=8000, num_channels=1)
        )
    )
    assert media["call_sid"] == "call-1"
    assert media["event"] == "media"
    clear = json.loads(await s.serialize(InterruptionFrame()))
    assert clear == {"event": "clear", "stream_sid": "sid-1", "call_sid": "call-1"}


async def test_custom_event_handler():
    s = await _serializer()
    seen = []

    async def handler(serializer, message):
        seen.append(message["event"])
        return TextFrame(text=message["note"])

    s.register_event_handler("note", handler)
    frame = await s.deserialize(json.dumps({"event": "note", "note": "hi"}))
    assert seen == ["note"]
    assert isinstance(frame, TextFrame) and frame.text == "hi"
    # Registration is per-instance.
    other = await _serializer()
    assert await other.deserialize(json.dumps({"event": "note", "note": "hi"})) is None
