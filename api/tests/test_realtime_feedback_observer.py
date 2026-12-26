import asyncio
import re
from types import SimpleNamespace

import pytest
from pipecat.frames.frames import (
    ErrorFrame,
    InterimTranscriptionFrame,
    MetricsFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSTextFrame,
)
from pipecat.metrics.metrics import TTFBMetricsData
from pipecat.observers.base_observer import FramePushed
from pipecat.processors.frame_processor import FrameDirection
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import TransportParams
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from api.services.pipecat.in_memory_buffers import InMemoryLogsBuffer
from api.services.pipecat.realtime_feedback_observer import (
    RealtimeFeedbackObserver,
    register_turn_log_handlers,
)
from api.services.pipecat.transcript_log_coordinator import TranscriptLogCoordinator


class _FakeAggregator:
    def __init__(self):
        self.handlers = {}

    def event_handler(self, event_name):
        def decorator(handler):
            self.handlers[event_name] = handler
            return handler

        return decorator


def _frame_pushed(frame, direction, *, source=None):
    return FramePushed(
        source=source or SimpleNamespace(),
        destination=SimpleNamespace(),
        frame=frame,
        direction=direction,
        timestamp=0,
    )


@pytest.mark.asyncio
async def test_observer_streams_upstream_only_transcription_frames():
    messages = []

    async def ws_sender(message):
        messages.append(message)

    observer = RealtimeFeedbackObserver(ws_sender=ws_sender)
    frame = TranscriptionFrame(
        "Hi there",
        user_id="user-1",
        timestamp="2026-01-01T00:00:00+00:00",
    )

    await observer.on_push_frame(_frame_pushed(frame, FrameDirection.UPSTREAM))

    assert messages == [
        {
            "type": "rtf-user-transcription",
            "payload": {
                "text": "Hi there",
                "final": True,
                "timestamp": "2026-01-01T00:00:00+00:00",
                "user_id": "user-1",
            },
        }
    ]


@pytest.mark.asyncio
async def test_observer_ignores_upstream_broadcast_transcription_sibling():
    messages = []

    async def ws_sender(message):
        messages.append(message)

    observer = RealtimeFeedbackObserver(ws_sender=ws_sender)
    frame = TranscriptionFrame(
        "Hi there",
        user_id="user-1",
        timestamp="2026-01-01T00:00:00+00:00",
    )
    frame.broadcast_sibling_id = 1234

    await observer.on_push_frame(_frame_pushed(frame, FrameDirection.UPSTREAM))

    assert messages == []


@pytest.mark.asyncio
async def test_agent_speech_is_logged_once_without_persisting_each_tts_word():
    messages = []

    async def ws_sender(message):
        messages.append(message)

    logs = InMemoryLogsBuffer(workflow_run_id=1)
    feedback = RealtimeFeedbackObserver(ws_sender=ws_sender, logs_buffer=logs)
    speak = TTSSpeakFrame(
        "Alex calling.", append_to_context=False, persist_to_logs=True
    )
    request = _frame_pushed(speak, FrameDirection.DOWNSTREAM)
    # A request may be visible both in the call and at several agent processors.
    await asyncio.gather(*(feedback.on_push_frame(request) for _ in range(3)))

    output = BaseOutputTransport(TransportParams())
    for word in ("Alex", " calling."):
        frame = TTSTextFrame(word, aggregated_by="word")
        frame.append_to_context = False
        await feedback.on_push_frame(_frame_pushed(frame, FrameDirection.DOWNSTREAM))
        await feedback.on_push_frame(
            _frame_pushed(frame, FrameDirection.DOWNSTREAM, source=output)
        )

    assert [event["payload"]["text"] for event in logs.get_events()] == [
        "Alex calling."
    ]
    assert [event["payload"]["text"] for event in messages] == ["Alex", " calling."]


@pytest.mark.asyncio
async def test_observer_waits_for_tts_text_from_output_transport():
    messages = []

    async def ws_sender(message):
        messages.append(message)

    observer = RealtimeFeedbackObserver(ws_sender=ws_sender)
    frame = TTSTextFrame("Hello", aggregated_by="word")
    frame.pts = 123

    await observer.on_push_frame(_frame_pushed(frame, FrameDirection.DOWNSTREAM))
    assert messages == []

    output_transport = BaseOutputTransport(TransportParams())
    await observer.on_push_frame(
        _frame_pushed(
            frame,
            FrameDirection.DOWNSTREAM,
            source=output_transport,
        )
    )

    assert messages == [
        {
            "type": "rtf-bot-text",
            "payload": {"text": "Hello"},
        }
    ]


@pytest.mark.asyncio
async def test_observer_classifies_each_distinct_error_frame(monkeypatch):
    messages = []
    failures = []

    async def ws_sender(message):
        messages.append(message)

    def capture_failure(failure, **context):
        failures.append((failure, context))

    monkeypatch.setattr(
        "api.services.pipecat.realtime_feedback_observer.log_failure",
        capture_failure,
    )
    processor = type("DeepgramSTTService", (), {})()
    observer = RealtimeFeedbackObserver(ws_sender=ws_sender)

    first = ErrorFrame(
        "Authentication failed",
        processor=processor,
        exception=type("ProviderError", (Exception,), {"status_code": 401})(
            "Authentication failed"
        ),
    )
    repeat = ErrorFrame(
        "Authentication failed again",
        fatal=True,
        processor=processor,
        exception=type("ProviderError", (Exception,), {"status_code": 401})(
            "Authentication failed again"
        ),
    )

    await observer.on_push_frame(_frame_pushed(first, FrameDirection.UPSTREAM))
    await observer.on_push_frame(_frame_pushed(repeat, FrameDirection.UPSTREAM))
    await observer.on_push_frame(_frame_pushed(first, FrameDirection.DOWNSTREAM))

    # Distinct attempts are retained; re-observing the identical frame is not.
    assert len(messages) == 2
    assert len(failures) == 2
    assert failures[0][0].source.value == "stt"
    assert failures[0][0].type.value == "config_error"
    assert failures[0][0].error_owner.value == "user"
    assert failures[0][0].provider == "deepgram"
    assert failures[0][0].code == "deepgram-401"
    assert failures[0][1] == {"fatal": False}
    assert failures[1][1] == {"fatal": True}


@pytest.mark.asyncio
async def test_rejected_handshake_reason_reaches_the_pipeline_error_event(monkeypatch):
    messages = []

    async def ws_sender(message):
        messages.append(message)

    monkeypatch.setattr(
        "api.services.pipecat.realtime_feedback_observer.log_failure",
        lambda failure, **context: None,
    )
    processor = type("DeepgramTTSService", (), {})()
    observer = RealtimeFeedbackObserver(ws_sender=ws_sender)
    exc = InvalidStatus(
        Response(
            400,
            "Bad Request",
            Headers(),
            b'{"err_code":"Bad Request","err_msg":"Requested model does not support'
            b" the 'speed' parameter.\"}",
        )
    )
    frame = ErrorFrame(
        f"DeepgramTTSService#0 error: {exc}",
        fatal=True,
        processor=processor,
        exception=exc,
    )

    await observer.on_push_frame(_frame_pushed(frame, FrameDirection.UPSTREAM))

    payload = messages[0]["payload"]
    reason = "Requested model does not support the 'speed' parameter."
    assert payload["error"] == f"DeepgramTTSService#0 error: {exc} ({reason})"
    assert payload["exception_message"] == f"{exc} ({reason})"


@pytest.mark.asyncio
async def test_observer_treats_unusable_processor_error_as_terminal(monkeypatch):
    messages = []
    failures = []

    async def ws_sender(message):
        messages.append(message)

    monkeypatch.setattr(
        "api.services.pipecat.realtime_feedback_observer.log_failure",
        lambda failure, **context: failures.append((failure, context)),
    )
    processor = BaseOutputTransport(TransportParams())
    await processor.set_usable(False)
    observer = RealtimeFeedbackObserver(ws_sender=ws_sender)

    frame = ErrorFrame("Transport can no longer write", processor=processor)
    await observer.on_push_frame(_frame_pushed(frame, FrameDirection.UPSTREAM))

    assert failures[0][1] == {"fatal": True}
    assert messages[0]["payload"]["fatal"] is True


@pytest.mark.asyncio
async def test_turn_log_handlers_persist_user_message_added_events():
    logs_buffer = InMemoryLogsBuffer(workflow_run_id=123)
    coordinator = TranscriptLogCoordinator(logs_buffer)
    user_aggregator = _FakeAggregator()
    assistant_aggregator = _FakeAggregator()

    register_turn_log_handlers(coordinator, user_aggregator, assistant_aggregator)

    assert "on_user_turn_message_added" in user_aggregator.handlers
    assert "on_user_turn_stopped" not in user_aggregator.handlers

    logs_buffer.set_current_node("node-a", "Node A")
    await user_aggregator.handlers["on_user_turn_message_added"](
        user_aggregator,
        SimpleNamespace(
            content="Hi there",
            timestamp="2026-01-01T00:00:00+00:00",
        ),
    )
    logs_buffer.set_current_node("node-b", "Node B")
    await coordinator.record_turn_ended(1, interrupted=False)

    events = logs_buffer.get_events()
    assert len(events) == 1
    assert events[0]["type"] == "rtf-user-transcription"
    assert events[0]["payload"] == {
        "text": "Hi there",
        "final": True,
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    assert events[0]["turn"] == 1
    assert events[0]["node_id"] == "node-a"
    assert events[0]["node_name"] == "Node A"


@pytest.mark.asyncio
async def test_empty_interrupted_assistant_turn_does_not_claim_next_message():
    logs = InMemoryLogsBuffer(workflow_run_id=1)
    coordinator = TranscriptLogCoordinator(logs)
    user, assistant = _FakeAggregator(), _FakeAggregator()
    register_turn_log_handlers(coordinator, user, assistant)
    await coordinator.record_turn_started(1)
    await coordinator.record_bot_started_speaking(1, "first-start")
    await coordinator.record_turn_ended(1, interrupted=True)
    await coordinator.record_bot_stopped_speaking(1, "first-stop")
    await assistant.handlers["on_assistant_turn_stopped"](
        assistant, SimpleNamespace(content="", timestamp="first-transcript")
    )
    assert logs.get_events() == []

    await coordinator.record_turn_started(2)
    await coordinator.record_bot_started_speaking(2, "second-start")
    await assistant.handlers["on_assistant_turn_stopped"](
        assistant,
        SimpleNamespace(content="Call us back.", timestamp="second-transcript"),
    )
    await coordinator.record_bot_stopped_speaking(2, "second-stop")
    await coordinator.record_turn_ended(2, interrupted=False)
    [event] = logs.get_events()
    assert event["turn"] == 2
    assert event["payload"]["text"] == "Call us back."
    assert event["payload"]["timestamp"] == "second-start"
    assert event["payload"]["end_timestamp"] == "second-stop"


@pytest.mark.asyncio
async def test_empty_assistant_segments_do_not_add_blank_lines():
    logs = InMemoryLogsBuffer(workflow_run_id=1)
    coordinator = TranscriptLogCoordinator(logs)
    await coordinator.record_turn_started(1)
    for text in ("", "Hello.", "", "How can I help?", ""):
        await coordinator.record_assistant_transcript(text=text, timestamp=None)
    await coordinator.record_turn_ended(1, interrupted=False)
    [event] = logs.get_events()
    assert event["payload"]["text"] == "Hello.\nHow can I help?"


@pytest.mark.asyncio
async def test_coordinator_attaches_speaking_intervals_to_logged_transcript_events():
    logs_buffer = InMemoryLogsBuffer(workflow_run_id=123)
    coordinator = TranscriptLogCoordinator(logs_buffer)

    user_aggregator = _FakeAggregator()
    assistant_aggregator = _FakeAggregator()
    register_turn_log_handlers(coordinator, user_aggregator, assistant_aggregator)

    await coordinator.record_turn_started(1)
    await coordinator.record_user_started_speaking(1)
    await coordinator.record_user_stopped_speaking(1)
    await user_aggregator.handlers["on_user_turn_message_added"](
        user_aggregator,
        SimpleNamespace(
            content="January fifth",
            timestamp="aggregator-user-start",
        ),
    )

    await coordinator.record_bot_started_speaking(1)
    await assistant_aggregator.handlers["on_assistant_turn_stopped"](
        assistant_aggregator,
        SimpleNamespace(
            content="Thank you",
            timestamp="aggregator-bot-start",
        ),
    )
    await assistant_aggregator.handlers["on_assistant_turn_stopped"](
        assistant_aggregator,
        SimpleNamespace(
            content="You're welcome",
            timestamp="second-aggregator-bot-start",
        ),
    )
    await coordinator.record_bot_stopped_speaking(1)
    await coordinator.record_turn_ended(1, interrupted=False)

    user_event, bot_event = [
        event
        for event in logs_buffer.get_events()
        if event["type"] in {"rtf-user-transcription", "rtf-bot-text"}
    ]

    assert user_event["turn"] == 1
    assert bot_event["turn"] == 1
    assert user_event["payload"]["timestamp"] != "aggregator-user-start"
    assert re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+00:00$",
        user_event["payload"]["timestamp"],
    )
    assert user_event["payload"]["end_timestamp"]
    assert bot_event["payload"]["timestamp"] != "aggregator-bot-start"
    assert bot_event["payload"]["text"] == "Thank you\nYou're welcome"
    assert re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+00:00$",
        bot_event["payload"]["timestamp"],
    )
    assert bot_event["payload"]["end_timestamp"]


@pytest.mark.asyncio
async def test_user_speaking_frames_define_full_multi_segment_turn_envelope():
    logs_buffer = InMemoryLogsBuffer(workflow_run_id=123)
    coordinator = TranscriptLogCoordinator(logs_buffer)
    user_aggregator = _FakeAggregator()
    assistant_aggregator = _FakeAggregator()
    register_turn_log_handlers(coordinator, user_aggregator, assistant_aggregator)

    await coordinator.record_turn_started(2)
    await coordinator.record_user_started_speaking(2, "2026-07-14T09:55:22.132+00:00")
    await coordinator.record_user_stopped_speaking(2, "2026-07-14T09:55:27.713+00:00")
    await user_aggregator.handlers["on_user_turn_message_added"](
        user_aggregator,
        SimpleNamespace(
            content="Yeah, yeah. I'm just like,",
            timestamp="2026-07-14T09:55:22.132+00:00",
        ),
    )

    # The user resumes before the bot speaks, so this remains canonical Turn 2.
    await coordinator.record_user_started_speaking(2, "2026-07-14T09:55:28.393+00:00")
    await coordinator.record_user_stopped_speaking(2, "2026-07-14T09:55:29.994+00:00")
    await user_aggregator.handlers["on_user_turn_message_added"](
        user_aggregator,
        SimpleNamespace(
            content="what to get",
            timestamp="2026-07-14T09:55:28.393+00:00",
        ),
    )
    await coordinator.record_turn_ended(2, interrupted=False)

    user_event = logs_buffer.get_events()[0]
    assert user_event["turn"] == 2
    assert user_event["payload"] == {
        "text": "Yeah, yeah. I'm just like,\nwhat to get",
        "final": True,
        "timestamp": "2026-07-14T09:55:22.132+00:00",
        "end_timestamp": "2026-07-14T09:55:29.994+00:00",
    }


@pytest.mark.asyncio
async def test_appended_events_are_not_mutated_by_later_turn_activity():
    logs_buffer = InMemoryLogsBuffer(workflow_run_id=123)
    first = {"type": "rtf-bot-text", "payload": {"text": "First"}}

    await logs_buffer.append(first, turn=1)
    first["payload"]["text"] = "Mutated outside the buffer"
    logs_buffer.set_current_turn(2)
    await logs_buffer.append({"type": "rtf-bot-text", "payload": {"text": "Second"}})

    assert logs_buffer.get_events()[0]["payload"] == {"text": "First"}


@pytest.mark.asyncio
async def test_stored_events_are_sorted_by_event_timestamp_not_payload_timestamp():
    logs_buffer = InMemoryLogsBuffer(workflow_run_id=123)

    await logs_buffer.append(
        {
            "type": "rtf-bot-text",
            "payload": {"text": "Speech started first", "timestamp": "payload-1"},
        },
        timestamp="2026-01-01T00:00:02.000+00:00",
        turn=1,
    )
    await logs_buffer.append(
        {
            "type": "rtf-node-transition",
            "payload": {"timestamp": "payload-2"},
        },
        timestamp="2026-01-01T00:00:01.000+00:00",
        turn=1,
    )

    assert [event["timestamp"] for event in logs_buffer.get_events()] == [
        "2026-01-01T00:00:01.000+00:00",
        "2026-01-01T00:00:02.000+00:00",
    ]


@pytest.mark.asyncio
async def test_completed_user_turn_does_not_reuse_speaking_frame_timestamps():
    logs_buffer = InMemoryLogsBuffer(workflow_run_id=123)
    coordinator = TranscriptLogCoordinator(logs_buffer)

    await coordinator.record_turn_started(1)
    await coordinator.record_user_started_speaking(1, "2026-01-01T00:00:01.000+00:00")
    await coordinator.record_user_stopped_speaking(1, "2026-01-01T00:00:02.000+00:00")
    await coordinator.record_user_transcript(text="First", timestamp=None)
    await coordinator.record_turn_ended(1, interrupted=False)

    await coordinator.record_turn_started(2)
    await coordinator.record_user_started_speaking(2, "2026-01-01T00:00:10.000+00:00")
    await coordinator.record_user_stopped_speaking(2, "2026-01-01T00:00:12.000+00:00")
    await coordinator.record_user_transcript(text="Second", timestamp=None)
    await coordinator.record_turn_ended(2, interrupted=False)

    second_event = logs_buffer.get_events()[-1]
    assert second_event["payload"]["timestamp"] == "2026-01-01T00:00:10.000+00:00"
    assert second_event["payload"]["end_timestamp"] == "2026-01-01T00:00:12.000+00:00"


@pytest.mark.asyncio
async def test_interrupted_bot_transcript_keeps_the_interrupted_turn_interval():
    logs_buffer = InMemoryLogsBuffer(workflow_run_id=2122)
    coordinator = TranscriptLogCoordinator(logs_buffer)

    await coordinator.record_turn_started(2)
    await coordinator.record_bot_started_speaking(2, "2026-07-14T13:33:02.254+00:00")

    # The user interrupts: logical Turn 2 ends and Turn 3 starts before the
    # output transport reports that Turn 2's audio has physically stopped.
    await coordinator.record_turn_ended(2, interrupted=True)
    await coordinator.record_turn_started(3)
    await coordinator.record_bot_stopped_speaking(2, "2026-07-14T13:33:03.817+00:00")
    await coordinator.record_assistant_transcript(
        text="A minivan, too easy,",
        timestamp="2026-07-14T13:33:06.654+00:00",
        event_timestamp="2026-07-14T13:33:03.819+00:00",
    )

    [event] = logs_buffer.get_events()
    assert event["type"] == "rtf-bot-text"
    assert event["timestamp"] == "2026-07-14T13:33:03.819+00:00"
    assert event["turn"] == 2
    assert event["payload"] == {
        "text": "A minivan, too easy,",
        "timestamp": "2026-07-14T13:33:02.254+00:00",
        "end_timestamp": "2026-07-14T13:33:03.817+00:00",
    }

    await coordinator.record_bot_started_speaking(3, "2026-07-14T13:33:06.654+00:00")
    assert event["payload"]["timestamp"] == "2026-07-14T13:33:02.254+00:00"


@pytest.mark.asyncio
async def test_handoff_line_keeps_its_interval_when_the_next_agent_speaks_in_the_same_turn():
    """Run 2901: the handoff line, the destination's introduction and its reply
    all played within one logical turn. The two later lines are logged by their
    own playback path. Their timing must not stretch the handoff entry, and the
    reply's empty aggregator turn must not re-stamp it after them."""
    logs = InMemoryLogsBuffer(workflow_run_id=2901)
    coordinator = TranscriptLogCoordinator(logs)
    handoff = "Let me connect you with the right person. One moment please."

    await coordinator.record_turn_started(2)
    await coordinator.record_bot_started_speaking(2, "2026-10-18T19:23:49.536+00:00")
    await coordinator.record_bot_stopped_speaking(2, "2026-10-18T19:23:52.817+00:00")
    await coordinator.record_assistant_transcript(
        text=handoff,
        timestamp="2026-10-18T19:23:49.530+00:00",
        event_timestamp="2026-10-18T19:23:52.850+00:00",
    )
    # The introduction, then the generated reply right behind it.
    await coordinator.record_bot_started_speaking(2, "2026-10-18T19:23:54.376+00:00")
    await coordinator.record_bot_stopped_speaking(2, "2026-10-18T19:23:56.416+00:00")
    await coordinator.record_bot_started_speaking(2, "2026-10-18T19:23:56.418+00:00")
    await coordinator.record_assistant_transcript(
        text="",
        timestamp="2026-10-18T19:23:54.300+00:00",
        event_timestamp="2026-10-18T19:23:56.601+00:00",
    )
    await coordinator.record_bot_stopped_speaking(2, "2026-10-18T19:24:02.019+00:00")
    await coordinator.record_turn_ended(2, interrupted=False)

    [event] = logs.get_events()
    assert event["timestamp"] == "2026-10-18T19:23:52.850+00:00"
    assert event["payload"] == {
        "text": handoff,
        "timestamp": "2026-10-18T19:23:49.536+00:00",
        "end_timestamp": "2026-10-18T19:23:52.817+00:00",
    }


@pytest.mark.asyncio
async def test_a_response_after_a_pause_in_the_same_turn_is_its_own_entry():
    """A tool ran between two responses, with too little silence for the turn
    tracker to end the turn. The second response's transcript lands before its
    audio starts; it still gets its own interval, not the first one's."""
    logs = InMemoryLogsBuffer(workflow_run_id=1)
    coordinator = TranscriptLogCoordinator(logs)

    await coordinator.record_turn_started(1)
    await coordinator.record_bot_started_speaking(1, "t0")
    await coordinator.record_assistant_transcript(
        text="Let me check.", timestamp=None, event_timestamp="e1"
    )
    await coordinator.record_bot_stopped_speaking(1, "t1")
    await coordinator.record_assistant_transcript(
        text="It is ready.", timestamp=None, event_timestamp="e2"
    )
    await coordinator.record_bot_started_speaking(1, "t2")
    await coordinator.record_bot_stopped_speaking(1, "t3")
    await coordinator.record_turn_ended(1, interrupted=False)

    first, second = logs.get_events()
    assert (first["turn"], second["turn"]) == (1, 1)
    assert first["payload"] == {
        "text": "Let me check.",
        "timestamp": "t0",
        "end_timestamp": "t1",
    }
    assert second["payload"] == {
        "text": "It is ready.",
        "timestamp": "t2",
        "end_timestamp": "t3",
    }


@pytest.mark.asyncio
async def test_ttfb_is_forwarded_and_persisted_for_every_stage_tagged_with_kind():
    messages = []

    async def ws_sender(message):
        messages.append(message)

    logs = InMemoryLogsBuffer(workflow_run_id=1)
    observer = RealtimeFeedbackObserver(ws_sender=ws_sender, logs_buffer=logs)
    for processor, value in (
        ("VendorSTTService#3", 0.3),
        ("VendorLLMService#19", 0.8),
        ("VendorTTSService#11", 0.2),
        # Not an AI service: dropped rather than filed under a wrong stage.
        ("BaseOutputTransport#0", 0.1),
    ):
        frame = MetricsFrame(
            data=[TTFBMetricsData(processor=processor, model=None, value=value)]
        )
        await observer.on_push_frame(_frame_pushed(frame, FrameDirection.DOWNSTREAM))

    expected = [("stt", 0.3), ("llm", 0.8), ("tts", 0.2)]
    for events in (messages, logs.get_events()):
        assert [
            (event["payload"]["kind"], event["payload"]["ttfb_seconds"])
            for event in events
        ] == expected
        assert {event["type"] for event in events} == {"rtf-ttfb-metric"}


@pytest.mark.asyncio
async def test_duplex_caption_ids_reach_websocket_for_both_speakers():
    messages = []

    async def send(message):
        messages.append(message)

    observer = RealtimeFeedbackObserver(ws_sender=send)
    for cls in (InterimTranscriptionFrame, TranscriptionFrame):
        frame = cls("Hello", user_id="", timestamp="now")
        frame.metadata["duplex_transcript_id"] = "session:user"
        await observer.on_push_frame(_frame_pushed(frame, FrameDirection.UPSTREAM))
    text = TTSTextFrame("Hi", text_type="word")
    text.metadata["duplex_transcript_id"] = "session:bot"
    await observer.on_push_frame(
        _frame_pushed(
            text,
            FrameDirection.DOWNSTREAM,
            source=BaseOutputTransport(TransportParams()),
        )
    )
    assert [m["payload"]["duplex_transcript_id"] for m in messages] == [
        "session:user",
        "session:user",
        "session:bot",
    ]
