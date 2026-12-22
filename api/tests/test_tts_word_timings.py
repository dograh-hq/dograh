"""Exercise estimated timestamps on Pipecat's actual output queue."""

import asyncio
from types import SimpleNamespace

import pytest
from pipecat.frames.frames import (
    ErrorFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    SpeechBoundaryFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSTextFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.tests.mock_tts_service import MockTTSService
from pipecat.tests.utils import WaitUntilFrame, run_test
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import TransportParams

from api.services.configuration.registry import (
    CartesiaTTSConfiguration,
    DeepgramTTSConfiguration,
    SarvamTTSConfiguration,
)
from api.services.pipecat.audio_config import AudioConfig
from api.services.pipecat.pipeline_builder import build_agent_generation_pipeline
from api.services.pipecat.service_factory import create_tts_service
from api.services.pipecat.speech_playback import PlaybackOutcome, SpeechPlaybackTracker


class PassThrough(FrameProcessor):
    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


def generation(tts):
    return build_agent_generation_pipeline(PassThrough(), tts, PassThrough())


def audio(ms, context):
    return TTSAudioRawFrame(b"\x01\x00" * (16 * ms), 16000, 1, context_id=context)


class Output(BaseOutputTransport):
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

    async def start(self, frame):
        await super().start(frame)
        await self.set_transport_ready(frame)

    async def write_frame(self, frame):
        if not isinstance(frame, TTSAudioRawFrame):
            return True
        if self.block_after is not None and self.played >= self.block_after:
            await self.release.wait()
        self.played += frame.num_frames // 16
        return True

    def observe(self, _, frame):
        if isinstance(frame, InterruptionFrame):
            self.release.set()
        if isinstance(frame, TTSTextFrame):
            self.words.append((self.played, frame))


@pytest.mark.parametrize(
    "config, expected",
    [
        pytest.param(
            SarvamTTSConfiguration(api_key="test", model="bulbul:v3"),
            True,
            id="sarvam-v3",
        ),
        pytest.param(
            SarvamTTSConfiguration(api_key="test", model="bulbul:v4-flash"),
            True,
            id="sarvam-v4-flash",
        ),
        pytest.param(
            SarvamTTSConfiguration(api_key="test", model="bulbul:v3-beta"),
            False,
            id="sarvam-v3-beta",
        ),
        pytest.param(
            SarvamTTSConfiguration(api_key="test", model="bulbul:v2", voice="anushka"),
            False,
            id="sarvam-v2",
        ),
        pytest.param(DeepgramTTSConfiguration(api_key="test"), False, id="deepgram"),
        pytest.param(CartesiaTTSConfiguration(api_key="test"), False, id="cartesia"),
    ],
)
def test_only_validated_sarvam_models_opt_into_word_estimates(config, expected):
    service = create_tts_service(
        SimpleNamespace(tts=config),
        AudioConfig(transport_in_sample_rate=16000, transport_out_sample_rate=16000),
    )
    assert service.estimate_word_timestamps is expected
    generation(service)
    assert service.estimate_word_timestamps is expected


@pytest.mark.asyncio
async def test_cascade_leaves_untimed_services_at_sentence_granularity():
    service = MockTTSService(
        sample_rate=16000, mock_audio_duration_ms=100, frame_delay=0
    )
    output = Output()
    await run_test(
        Pipeline([generation(service), output]),
        frames_to_send=[TTSSpeakFrame("Hello there.")],
    )
    assert [(word.text, word.estimated_word_end) for _, word in output.words] == [
        ("Hello there.", None)
    ]


@pytest.mark.asyncio
async def test_interrupted_greeting_counts_only_written_words():
    service = MockTTSService(
        sample_rate=16000,
        mock_audio_duration_ms=200,
        frame_delay=0,
        estimate_word_timestamps=True,
    )
    output = Output()
    output.block_after = 100
    tracker = SpeechPlaybackTracker()
    tracker.bind_output(output)
    speech = tracker.create(greeting=True)
    speech.text = "Hello there."
    await run_test(
        Pipeline([generation(service), output]),
        frames_to_send=[
            SpeechBoundaryFrame(speech.id, beginning=True),
            TTSSpeakFrame(speech.text, append_to_context=False),
            WaitUntilFrame(lambda: output.played == 100),
            InterruptionFrame(),
        ],
    )
    assert speech.outcome == PlaybackOutcome.INTERRUPTED
    assert speech.delivered_text == "Hello"
    assert [w.text for _, w in output.words] == ["Hello"]
    assert speech.timing_source == "estimated"


@pytest.mark.asyncio
async def test_partial_synthesis_failure_cannot_commit_the_requested_greeting():
    class FailingService(MockTTSService):
        async def run_tts(self, text, context_id):
            yield audio(60, context_id)
            yield ErrorFrame(error="Incomplete synthesis")

    service = FailingService(sample_rate=16000, estimate_word_timestamps=True)
    output = Output()
    tracker = SpeechPlaybackTracker()
    tracker.bind_output(output)
    speech = tracker.create(greeting=True)
    speech.text = "Only part of this greeting arrived."
    await run_test(
        Pipeline([generation(service), output]),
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
async def test_cascade_interruption_keeps_only_written_words_in_context():
    output = Output()
    output.block_after = 100
    service = MockTTSService(
        sample_rate=16000,
        mock_audio_duration_ms=200,
        frame_delay=0,
        estimate_word_timestamps=True,
    )
    context = LLMContext()
    assistant = LLMContextAggregatorPair(context).assistant()
    await run_test(
        Pipeline([generation(service), output, assistant]),
        frames_to_send=[
            LLMFullResponseStartFrame(),
            LLMTextFrame("One two six ten."),
            LLMFullResponseEndFrame(),
            WaitUntilFrame(lambda: len(output.words) == 2),
            InterruptionFrame(),
            WaitUntilFrame(lambda: bool(context.messages)),
            LLMFullResponseStartFrame(),
            LLMTextFrame("Again"),
            LLMFullResponseEndFrame(),
        ],
    )
    assert context.messages == [
        {"role": "assistant", "content": "One two"},
        {"role": "assistant", "content": "Again"},
    ]
