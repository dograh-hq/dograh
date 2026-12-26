"""Two-way PCM across the real Pipecat media sender, without dialing a provider."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from pipecat.frames.frames import EndFrame, InputAudioRawFrame, OutputAudioRawFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.tests.mock_transport import MockTransport
from pipecat.transports.base_transport import TransportParams

from api.services.pipecat.audio_bridge import CallAudioBridge
from api.services.pipecat.audio_config import AudioConfig
from api.services.pipecat.pipeline_builder import create_pipeline_task
from api.services.pipecat.worker_runner import (
    run_pipeline_worker,
    wait_for_pipeline_worker_started,
)


def tone(rate, frequency):
    t = np.arange(rate // 50) / rate
    return (np.sin(2 * np.pi * frequency * t) * 8000).astype(np.int16).tobytes()


def strength(blocks, rate, frequency):
    """Transport writes can combine multiple 20 ms bridge frames."""
    chunks = (np.frombuffer(block, dtype=np.int16) for block in blocks if block)
    return max(
        abs(np.fft.rfft(chunk)[frequency * len(chunk) // rate]) / len(chunk)
        for chunk in chunks
    )


@pytest.mark.parametrize(
    "call_rate, peer_rate",
    [(8000, 16000), (16000, 8000)],
    ids=["phone-to-browser", "browser-to-phone"],
)
async def test_bridge_works_in_both_directions(monkeypatch, call_rate, peer_rate):
    transport = MockTransport(
        TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=call_rate,
            audio_out_sample_rate=call_rate,
            audio_out_end_silence_secs=0,
        )
    )
    output = transport.output()
    write = AsyncMock(wraps=output.write_audio_frame)
    monkeypatch.setattr(output, "write_audio_frame", write)
    worker = create_pipeline_task(
        Pipeline([transport.input(), output]), 42, AudioConfig(call_rate, call_rate)
    )
    bridge = CallAudioBridge(transport)
    worker.add_observer(bridge)
    task = asyncio.create_task(run_pipeline_worker(worker))
    try:
        await wait_for_pipeline_worker_started(worker, run_task=task)
        received, mixed = [], []
        with (
            bridge.connect(sample_rate=peer_rate) as peer,
            bridge.listen(sample_rate=16000) as listener,
        ):
            for _ in range(20):
                await worker.queue_frame(
                    InputAudioRawFrame(tone(call_rate, 400), call_rate, 1)
                )
                await peer.send(tone(peer_rate, 900))
                incoming, both = await asyncio.gather(peer.recv(), listener.recv())
                received.append(incoming)
                mixed.append(both)
    finally:
        await worker.queue_frame(EndFrame())
        await asyncio.wait_for(task, 3)

    # The call side uses Pipecat's actual resampler and playout, in both cases.
    played = [call.args[0] for call in write.await_args_list]
    assert played and all(frame.sample_rate == call_rate for frame in played)
    assert all(len(block) == peer_rate // 50 * 2 for block in received)
    assert strength([frame.audio for frame in played], call_rate, 900) > 2000
    assert strength(received, peer_rate, 400) > 2000
    assert strength(received, peer_rate, 900) < 200
    assert strength(mixed, 16000, 400) > 2000
    assert strength(mixed, 16000, 900) > 2000
    assert not bridge.in_use


def pcm(value):
    return np.full(320, value, dtype=np.int16).tobytes()


async def test_only_transport_playout_is_mixed_once_and_listeners_are_read_only():
    source, sink = object(), SimpleNamespace(send_audio=AsyncMock())
    bridge = CallAudioBridge(SimpleNamespace(input=lambda: source, output=lambda: sink))
    with (
        bridge.listen(sample_rate=16000) as listener,
        bridge.connect(sample_rate=16000) as peer,
    ):
        assert not hasattr(listener, "send")
        await peer.send(pcm(5000))
        assert sink.send_audio.await_count == 1
        # Unplayed speech and intermediate pipeline copies must never enter the mix.
        for origin, frame in [
            (object(), InputAudioRawFrame(pcm(10000), 16000, 1)),
            (source, InputAudioRawFrame(pcm(1500), 16000, 1)),
            (sink, OutputAudioRawFrame(pcm(2000), 16000, 1)),
        ]:
            await bridge.on_push_frame(SimpleNamespace(source=origin, frame=frame))
        assert await listener.recv() == pcm(3500)
        assert await peer.recv() == pcm(1500)
        assert await listener.recv() == bytes(640)
        assert await peer.recv() == bytes(640)


async def test_backlog_is_bounded_and_mixing_saturates():
    transport = MockTransport()
    bridge = CallAudioBridge(transport)
    with bridge.listen(sample_rate=16000) as listener:
        for i in range(100):
            await bridge.on_push_frame(
                SimpleNamespace(
                    source=transport.input(), frame=InputAudioRawFrame(pcm(i), 16000, 1)
                )
            )
        # Only the last 200 ms are retained.
        assert await listener.recv() == pcm(90)
    with bridge.listen(sample_rate=16000) as listener:
        for sign in (1, -1):
            for source, cls in [
                (transport.input(), InputAudioRawFrame),
                (transport.output(), OutputAudioRawFrame),
            ]:
                await bridge.on_push_frame(
                    SimpleNamespace(
                        source=source, frame=cls(pcm(sign * 25000), 16000, 1)
                    )
                )
        assert await listener.recv() == pcm(32767)
        assert await listener.recv() == pcm(-32768)


async def test_exclusive_peer_releases_on_failure_and_cannot_write_after_close():
    sink = SimpleNamespace(send_audio=AsyncMock())
    bridge = CallAudioBridge(SimpleNamespace(input=object, output=lambda: sink))
    with pytest.raises(ConnectionError), bridge.connect(sample_rate=8000) as old:
        with (
            pytest.raises(RuntimeError, match="already has"),
            bridge.connect(sample_rate=16000),
        ):
            pytest.fail("admitted a second writer")
        with pytest.raises(ValueError, match="20 ms"):
            await old.send(bytes(640))
        raise ConnectionError
    assert not bridge.peer_connected
    with bridge.connect(sample_rate=16000) as new:
        with pytest.raises(RuntimeError, match="closed"):
            await old.send(bytes(320))
        with pytest.raises(RuntimeError, match="closed"):
            await old.recv()
        assert not sink.send_audio.called
        await new.send(bytes(640))
        assert sink.send_audio.await_count == 1
