"""Exercise estimated timestamps on Pipecat's actual output queue."""

import asyncio

import pytest
from pipecat.frames.frames import (
    AggregatedTextFrame,
    ErrorFrame,
    InterruptionFrame,
    LLMAssistantPushAggregationFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    SpeechBoundaryFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSTextFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
)
from pipecat.tests.mock_transport import MockOutputTransport
from pipecat.tests.mock_tts_service import MockTTSService
from pipecat.tests.utils import WaitUntilFrame, run_test
from pipecat.transports.base_transport import TransportParams
from pipecat.utils.text.base_text_aggregator import TextType

from api.services.pipecat.recording_word_timings import word_end_times
from api.services.pipecat.speech_playback import PlaybackOutcome, SpeechPlaybackTracker
from api.services.pipecat.tts_word_timings import (
    ESTIMATED_WORD_END,
    TTSWordTimingProcessor,
    mark_failed_synthesis,
)


def test_pause_aware_weights():
    # sqrt(4) + 1.5 for the interior pause, sqrt(1), sqrt(9).
    assert word_end_times(["wait,", "a", "minute123!"], 7.5) == pytest.approx(
        [3.5, 4.5, 7.5]
    )
    assert word_end_times(["क।", "?"], 3.5) == pytest.approx([2.5, 3.5])
    assert word_end_times(["..."], 0) == []


def audio(ms, context="a"):
    return TTSAudioRawFrame(b"\x01\x00" * (16 * ms), 16000, 1, context_id=context)


def sentence(text, context="a", segment_id=10):
    frame = TTSTextFrame(
        text, TextType.SENTENCE, context_id=context, segment_id=segment_id
    )
    frame.will_be_spoken = True
    return frame


class Output(MockOutputTransport):
    def __init__(self):
        super().__init__(
            TransportParams(
                audio_out_enabled=True,
                audio_out_sample_rate=16000,
                audio_out_end_silence_secs=0,
                audio_out_10ms_chunks=2,
            )
        )
        self.played = 0
        self.words = []
        self.block_after = None
        self.release = asyncio.Event()
        self.add_event_handler("on_after_push_frame", self.observe)

    async def write_audio_frame(self, frame):
        if self.block_after is not None and self.played >= self.block_after:
            await self.release.wait()
        self.played += frame.num_frames // 16
        return True

    def observe(self, _, frame):
        if isinstance(frame, InterruptionFrame):
            self.release.set()
        if isinstance(frame, TTSTextFrame):
            self.words.append((self.played, frame))


@pytest.mark.asyncio
async def test_text_first_shared_flush_and_queued_contexts():
    output = Output()
    second = sentence("day.", segment_id=20)
    second.append_to_context = False
    await run_test(
        Pipeline([TTSWordTimingProcessor(output), output]),
        frames_to_send=[
            TTSStartedFrame("a"),
            sentence("Good,"),
            audio(100),
            second,
            audio(200),
            TTSStoppedFrame("a"),
            TTSStartedFrame("b"),
            sentence("Next", "b"),
            audio(80, "b"),
            TTSStoppedFrame("b"),
        ],
    )
    words = [word for _, word in output.words]
    assert [word.text for word in words] == ["Good,", "day.", "Next"]
    assert [word.segment_id for word in words] == [10, 20, 10]
    assert [word.append_to_context for word in words] == [True, False, True]
    assert [word.metadata[ESTIMATED_WORD_END] for word in words] == pytest.approx(
        [0.3 * 3.5 / (3.5 + 3**0.5), 0.3, 0.08]
    )
    assert all(
        word.pts is not None and word.text_type == TextType.WORD for word in words
    )
    assert [ms for ms, _ in output.words] == [220, 300, 380]


@pytest.mark.asyncio
async def test_inline_synthesis_resets_per_sentence_and_context_commits_once():
    output = Output()
    context = LLMContext()
    assistant = LLMContextAggregatorPair(context).assistant()
    service = MockTTSService(
        sample_rate=16000, mock_audio_duration_ms=100, frame_delay=0
    )
    await run_test(
        Pipeline([service, TTSWordTimingProcessor(output), output, assistant]),
        frames_to_send=[
            LLMFullResponseStartFrame(),
            AggregatedTextFrame("Hi my.", TextType.SENTENCE),
            AggregatedTextFrame("Good afternoon!", TextType.SENTENCE),
            LLMFullResponseEndFrame(),
        ],
    )
    assert [
        word.metadata[ESTIMATED_WORD_END] for _, word in output.words
    ] == pytest.approx([0.05, 0.1, 0.14, 0.2])
    assert context.messages == [
        {"role": "assistant", "content": "Hi my. Good afternoon!"}
    ]


@pytest.mark.asyncio
async def test_speak_commits_after_partial_last_chunk():
    output = Output()
    context = LLMContext()
    assistant = LLMContextAggregatorPair(context).assistant()
    service = MockTTSService(
        sample_rate=16000, mock_audio_duration_ms=105, frame_delay=0
    )
    await run_test(
        Pipeline([service, TTSWordTimingProcessor(output), output, assistant]),
        frames_to_send=[TTSSpeakFrame("Hello there.")],
    )
    assert [(ms, w.text) for ms, w in output.words] == [(60, "Hello"), (120, "there.")]
    assert context.messages == [{"role": "assistant", "content": "Hello there."}]


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_interrupted_greeting_counts_only_written_and_measurable_words(complete):
    output = Output()
    output.block_after = 100
    tracker = SpeechPlaybackTracker()
    tracker.bind_output(output)
    speech = tracker.create(greeting=True)
    speech.text = "Hello there."
    await run_test(
        Pipeline([TTSWordTimingProcessor(output), output]),
        frames_to_send=[
            SpeechBoundaryFrame(speech.id, beginning=True),
            TTSStartedFrame("a"),
            sentence(speech.text),
            audio(200),
            *([TTSStoppedFrame("a")] if complete else []),
            WaitUntilFrame(lambda: output.played == 100),
            InterruptionFrame(),
        ],
    )
    assert speech.outcome == PlaybackOutcome.INTERRUPTED
    assert speech.delivered_text == ("Hello" if complete else "")
    assert [w.text for _, w in output.words] == (["Hello"] if complete else [])
    if complete:
        assert speech.timing_source == "estimated"


@pytest.mark.asyncio
async def test_late_stop_does_not_drop_text_or_overtake_aggregation():
    output = Output()
    frames, _ = await run_test(
        Pipeline([TTSWordTimingProcessor(output), output]),
        frames_to_send=[
            TTSStartedFrame("a"),
            sentence("One two"),
            audio(100),
            WaitUntilFrame(lambda: output.played == 100),
            LLMAssistantPushAggregationFrame(),
            TTSStoppedFrame("a"),
        ],
    )
    assert [word.text for _, word in output.words] == ["One", "two"]
    assert [
        type(f)
        for f in frames
        if isinstance(f, (TTSTextFrame, LLMAssistantPushAggregationFrame))
    ] == [
        TTSTextFrame,
        TTSTextFrame,
        LLMAssistantPushAggregationFrame,
    ]


@pytest.mark.asyncio
async def test_native_and_recording_frames_pass_through_and_no_audio_has_no_words():
    output = Output()
    native = TTSTextFrame("Native", TextType.WORD, context_id="a")
    native.pts = 1
    recording = TTSTextFrame(
        "Recording", "recording", context_id="b", persist_to_logs=True
    )
    await run_test(
        Pipeline([TTSWordTimingProcessor(output), output]),
        frames_to_send=[
            TTSStartedFrame("a"),
            native,
            audio(100),
            TTSStoppedFrame("a"),
            TTSStartedFrame("b"),
            recording,
            audio(100, "b"),
            TTSStoppedFrame("b"),
            TTSStartedFrame("c"),
            sentence("No audio", "c"),
            TTSStoppedFrame("c"),
        ],
    )
    assert sorted(w.id for _, w in output.words) == sorted([native.id, recording.id])
    assert native.pts == 1
    assert recording.persist_to_logs


@pytest.mark.asyncio
async def test_partial_synthesis_failure_cannot_commit_the_requested_greeting():
    class FailingService(MockTTSService):
        async def run_tts(self, text, context_id):
            yield audio(60, context_id)
            yield ErrorFrame(error="Incomplete synthesis")

    service = FailingService(sample_rate=16000)
    mark_failed_synthesis(service)
    output = Output()
    tracker = SpeechPlaybackTracker()
    tracker.bind_output(output)
    speech = tracker.create(greeting=True)
    speech.text = "Only part of this greeting arrived."
    await run_test(
        Pipeline([service, TTSWordTimingProcessor(output), output]),
        frames_to_send=[
            SpeechBoundaryFrame(speech.id, beginning=True),
            TTSSpeakFrame(speech.text, append_to_context=False),
            SpeechBoundaryFrame(speech.id, beginning=False),
        ],
    )
    assert output.played == 60
    assert not output.words
    assert speech.outcome == PlaybackOutcome.FAILED
    assert speech.delivered_text == ""


@pytest.mark.asyncio
async def test_interruption_preserves_only_the_spoken_prefix_in_assistant_context():
    output = Output()
    output.block_after = 100
    context = LLMContext()
    assistant = LLMContextAggregatorPair(context).assistant()
    await run_test(
        Pipeline([TTSWordTimingProcessor(output), output, assistant]),
        frames_to_send=[
            LLMFullResponseStartFrame(),
            TTSStartedFrame("a"),
            sentence("One two six ten"),
            audio(200),
            TTSStoppedFrame("a"),
            WaitUntilFrame(lambda: len(output.words) == 2),
            InterruptionFrame(),
            WaitUntilFrame(lambda: bool(context.messages)),
            LLMFullResponseStartFrame(),
            TTSStartedFrame("b"),
            sentence("Again", "b"),
            audio(80, "b"),
            TTSStoppedFrame("b"),
            LLMFullResponseEndFrame(),
        ],
    )
    assert context.messages == [
        {"role": "assistant", "content": "One two"},
        {"role": "assistant", "content": "Again"},
    ]
