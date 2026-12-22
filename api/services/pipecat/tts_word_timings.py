"""Release untimed TTS text at estimated word ends on the output audio clock."""

from collections import deque
from dataclasses import dataclass, field, replace

from loguru import logger

from api.services.pipecat.recording_word_timings import word_end_times
from pipecat.frames.frames import (
    CancelFrame,
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMAssistantPushAggregationFrame,
    StopFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.tts_service import TTSService
from pipecat.utils.text.base_text_aggregator import TextType

ESTIMATED_WORD_END = "dograh_estimated_word_end"
SYNTHESIS_FAILED = "dograh_synthesis_failed"


def mark_failed_synthesis(tts: FrameProcessor) -> None:
    """Carry upstream TTS failures across the agent bridge on their own context.

    A stop can follow an error with just part of the requested audio. Fitting
    the full text to that shorter duration would report words never spoken.
    """
    if not isinstance(tts, TTSService) or not tts._push_text_frames:
        return
    failed_id: str | None = None

    def mark(service: TTSService, frame: Frame) -> None:
        nonlocal failed_id
        if isinstance(frame, ErrorFrame) and frame.processor is service:
            failed_id = service.get_active_audio_context_id()
        elif (
            failed_id
            and isinstance(frame, (TTSTextFrame, TTSStoppedFrame))
            and frame.context_id == failed_id
        ):
            frame.metadata[SYNTHESIS_FAILED] = True
            if isinstance(frame, TTSStoppedFrame):
                failed_id = None

    tts.add_event_handler("on_before_push_frame", mark)


def _untimed_sentence(frame: TTSTextFrame) -> bool:
    # Preserve provider timestamps and special frames such as recordings
    # and markup whose source text cannot be split at spoken word boundaries.
    return (
        frame.will_be_spoken
        and frame.text_type == TextType.SENTENCE
        and frame.pts is None
        and not frame.persist_to_logs
        and (not frame.raw_text or frame.raw_text == frame.text)
    )


@dataclass
class _Utterance:
    start: TTSStartedFrame
    generated: float = 0
    scheduled: float = 0
    played: float = 0
    origin_ns: int = 0
    pending: list[TTSTextFrame] = field(default_factory=list)
    words: deque[TTSTextFrame] = field(default_factory=deque)
    aggregation: LLMAssistantPushAggregationFrame | None = None

    def add_text(self, frame: TTSTextFrame) -> None:
        # Inline synthesis returns the PCM for each sentence before its text.
        # With text first, multiple sentences can share one WebSocket flush.
        inline = not self.pending and self.generated > self.scheduled
        self.pending.append(frame)
        if inline:
            self.schedule()

    def schedule(self) -> None:
        duration = self.generated - self.scheduled
        if duration <= 0 or not self.pending:
            return
        tokens = [(f, word) for f in self.pending for word in f.text.split()]
        ends = word_end_times([word for _, word in tokens], duration)
        logger.debug(
            "Pause Aware TTS timing context={} words={} duration_ms={}",
            self.start.context_id,
            len(tokens),
            round(duration * 1000),
        )
        for (source, text), end in zip(tokens, ends, strict=True):
            # replace gives each word a fresh frame ID for downstream observers.
            word = replace(source, text=text, text_type=TextType.WORD, raw_text=None)
            word.will_be_spoken = True
            word.interruptible = source.interruptible
            word.append_to_context = source.append_to_context
            word.transport_destination = source.transport_destination
            word.metadata = {
                **source.metadata,
                ESTIMATED_WORD_END: self.scheduled + end,
            }
            self.words.append(word)
        self.scheduled = self.generated
        self.pending.clear()


class TTSWordTimingProcessor(FrameProcessor):
    """Pair serialized TTS contexts with the chunks successfully written by output.

    Only text waits for a duration. Audio goes straight to the transport, which
    re-chunks it and drops its context ID. The start and stop frames survive
    that queue and identify the playing utterance even when synthesis is ahead.
    """

    def __init__(self, output: FrameProcessor):
        super().__init__()
        self._output = output
        self._building: _Utterance | None = None
        self._queued: dict[int, _Utterance] = {}
        self._playing: list[_Utterance] = []
        output.add_event_handler("on_after_push_frame", self._after_output)

    async def cleanup(self):
        self._output.remove_event_handler("on_after_push_frame", self._after_output)
        self._reset(interrupted=False)
        await super().cleanup()

    def _reset(self, *, interrupted: bool):
        def keep(utterance: _Utterance) -> bool:
            return interrupted and not utterance.start.interruptible

        self._queued = {k: u for k, u in self._queued.items() if keep(u)}
        self._playing = [u for u in self._playing if keep(u)]
        if self._building and not keep(self._building):
            self._building = None

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return

        current = self._building
        if isinstance(frame, (InterruptionFrame, CancelFrame, StopFrame)):
            self._reset(interrupted=isinstance(frame, InterruptionFrame))
        elif isinstance(frame, TTSStartedFrame):
            self._building = self._queued[frame.id] = _Utterance(frame)
        elif current and isinstance(frame, LLMAssistantPushAggregationFrame):
            # A standalone TTSSpeakFrame requests a commit before the stop,
            # but the stop flushes the final partial audio chunk.
            if current.pending or current.scheduled:
                current.aggregation = frame
                return
        elif (
            current
            and isinstance(frame, (TTSAudioRawFrame, TTSTextFrame, TTSStoppedFrame))
            and frame.context_id == current.start.context_id
        ):
            if isinstance(frame, TTSAudioRawFrame):
                current.generated += frame.num_frames / frame.sample_rate
            elif isinstance(frame, TTSTextFrame) and _untimed_sentence(frame):
                if not frame.metadata.get(SYNTHESIS_FAILED):
                    current.add_text(frame)
                return
            elif isinstance(frame, TTSStoppedFrame):
                self._building = None
                if not frame.metadata.get(SYNTHESIS_FAILED):
                    current.schedule()
                await self.push_frame(frame)
                if current.aggregation:
                    await self.push_frame(current.aggregation)
                return
        await self.push_frame(frame, direction)

    async def _after_output(self, output: FrameProcessor, frame: Frame):
        if isinstance(frame, TTSStartedFrame):
            # A direct recording can temporarily take over the output queue.
            if current := self._queued.pop(frame.id, None):
                # Pipecat serializes contexts. A missing stop must not keep an
                # abandoned response alive after the next one starts.
                self._playing = [current]
            else:
                self._playing.append(_Utterance(frame))
            return
        if not self._playing:
            return
        current = self._playing[-1]
        if isinstance(frame, TTSAudioRawFrame):
            duration = len(frame.audio) / (2 * frame.num_channels * frame.sample_rate)
            if not current.played:
                current.origin_ns = max(
                    0, output.get_clock().get_time() - round(duration * 1e9)
                )
            current.played += duration
        elif (
            isinstance(frame, TTSStoppedFrame)
            and frame.context_id == current.start.context_id
        ):
            # Late synthesis completion can arrive after all audio was written.
            self._playing.pop()
        else:
            return

        while (
            current.words
            and current.words[0].metadata[ESTIMATED_WORD_END] <= current.played + 1e-6
        ):
            word = current.words.popleft()
            word.pts = current.origin_ns + round(
                word.metadata[ESTIMATED_WORD_END] * 1e9
            )
            await output.push_frame(word)
