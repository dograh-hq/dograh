"""Bridge one running Pipecat call to a second audio endpoint on its worker.

Both directions at the peer boundary are 20 ms of mono signed 16-bit PCM at
the peer's sample rate. The call transport owns its wire codec and resamples
peer speech for playout. Call control decides when the peer may start sending.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

import numpy as np
from av import AudioFrame, AudioResampler

from pipecat.frames.frames import (
    AudioRawFrame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
    SpeechOutputAudioRawFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport

_FRAMES_PER_SECOND = 50
_FRAME_SECONDS = 1 / _FRAMES_PER_SECOND
_MAX_BUFFERED_FRAMES = 10
_MAX_PLAYOUT_LEAD = 0.100


def samples_per_frame(sample_rate: int) -> int:
    if sample_rate <= 0 or sample_rate % _FRAMES_PER_SECOND:
        raise ValueError("Sample rate must give whole samples per 20 ms")
    return sample_rate // _FRAMES_PER_SECOND


class _PcmBuffer:
    """A short buffer per source so a stalled reader skips to recent speech."""

    def __init__(self, sample_rate: int):
        self.sample_rate = sample_rate
        self.frame_bytes = samples_per_frame(sample_rate) * 2
        self._pcm = bytearray()
        self._format = None
        self._resampler = None

    def write(self, frame: AudioRawFrame):
        channels = frame.num_channels
        if (
            channels not in (1, 2)
            or not frame.audio
            or len(frame.audio) % (2 * channels)
        ):
            return
        source_format = (frame.sample_rate, channels)
        if source_format != self._format:
            self._format = source_format
            self._resampler = None
        if source_format == (self.sample_rate, 1):
            self._pcm.extend(frame.audio)
        else:
            if self._resampler is None:
                self._resampler = AudioResampler(
                    format="s16", layout="mono", rate=self.sample_rate
                )
            samples = np.frombuffer(frame.audio, dtype=np.int16)
            raw = AudioFrame.from_ndarray(
                samples[None, :],
                format="s16",
                layout="mono" if channels == 1 else "stereo",
            )
            raw.sample_rate = frame.sample_rate
            for chunk in self._resampler.resample(raw):
                self._pcm.extend(chunk.to_ndarray().tobytes())
        del self._pcm[: -_MAX_BUFFERED_FRAMES * self.frame_bytes]

    def read(self) -> bytes:
        chunk = bytes(self._pcm[: self.frame_bytes])
        del self._pcm[: self.frame_bytes]
        return chunk.ljust(self.frame_bytes, b"\0")


class AudioFeed:
    """Read-only, independently paced PCM. Only passive listeners mix playout."""

    def __init__(self, sample_rate: int, *, mix_playout: bool):
        self.sample_rate = sample_rate
        self._input = _PcmBuffer(sample_rate)
        self._playout = _PcmBuffer(sample_rate) if mix_playout else None
        self._next = 0.0
        self._closed = False

    async def recv(self) -> bytes:
        loop = asyncio.get_running_loop()
        await asyncio.sleep(max(0, self._next - loop.time()))
        if self._closed:
            raise RuntimeError("Audio feed closed")
        self._next = max(loop.time(), self._next) + _FRAME_SECONDS
        incoming = self._input.read()
        if self._playout is None:
            return incoming
        mixed = np.frombuffer(incoming, dtype=np.int16).astype(np.int32)
        mixed += np.frombuffer(self._playout.read(), dtype=np.int16)
        return mixed.clip(-32768, 32767).astype(np.int16).tobytes()


class AudioPeer(AudioFeed):
    """Duplex endpoint. Receives only the original leg, never its own playout."""

    def __init__(self, sample_rate: int, output: BaseOutputTransport):
        super().__init__(sample_rate, mix_playout=False)
        self._output = output
        self._next_send = 0.0

    async def send(self, pcm: bytes):
        if self._closed:
            raise RuntimeError("Audio peer closed")
        if len(pcm) != self._input.frame_bytes:
            raise ValueError("Expected 20 ms of mono PCM")
        # Bound speech queued by a fast sender without blocking the call.
        now = asyncio.get_running_loop().time()
        if self._next_send > now + _MAX_PLAYOUT_LEAD:
            return
        self._next_send = max(now, self._next_send) + _FRAME_SECONDS
        await self._output.send_audio(
            SpeechOutputAudioRawFrame(pcm, self.sample_rate, 1)
        )


class CallAudioBridge(BaseObserver):
    """Attach once to the original transport. No audio work until subscribed."""

    def __init__(self, transport: BaseTransport):
        super().__init__()
        self._input = transport.input()
        self._output = transport.output()
        self._feeds: set[AudioFeed] = set()
        self._peer: AudioPeer | None = None

    @property
    def in_use(self) -> bool:
        return bool(self._feeds)

    @property
    def peer_connected(self) -> bool:
        return self._peer is not None

    @contextmanager
    def listen(self, *, sample_rate: int) -> Iterator[AudioFeed]:
        feed = AudioFeed(sample_rate, mix_playout=True)
        self._feeds.add(feed)
        try:
            yield feed
        finally:
            self._feeds.remove(feed)
            feed._closed = True

    @contextmanager
    def connect(self, *, sample_rate: int) -> Iterator[AudioPeer]:
        """Reserve the only writable peer synchronously, including during setup."""
        if self._peer is not None:
            raise RuntimeError("Call already has an audio peer")
        peer = AudioPeer(sample_rate, self._output)
        self._peer = peer
        self._feeds.add(peer)
        try:
            yield peer
        finally:
            self._feeds.remove(peer)
            peer._closed = True
            self._peer = None

    async def on_push_frame(self, data: FramePushed):
        if not self._feeds:
            return
        frame = data.frame
        if data.source is self._input and isinstance(frame, InputAudioRawFrame):
            for feed in self._feeds:
                feed._input.write(frame)
        elif data.source is self._output and isinstance(frame, OutputAudioRawFrame):
            # Observe successful playout once, including any local mixing. Never
            # tee peer.send() directly, since queued speech may be interrupted.
            for feed in self._feeds:
                if feed._playout is not None:
                    feed._playout.write(frame)
