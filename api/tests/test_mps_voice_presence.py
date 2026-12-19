import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from api.services.observability import mps_voice as presence


def config(role="stt"):
    return SimpleNamespace(
        managed_service_version=2,
        is_realtime=False,
        **{role: SimpleNamespace(provider="dograh", api_key="service")},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["llm", "stt", "tts"])
async def test_heartbeat_and_cancellation(monkeypatch, role):
    messages = []
    renewed = asyncio.Event()
    correlation = str(uuid4())

    async def respond(request):
        assert request.url.path == "/api/v1/voice/presence"
        assert request.headers["Authorization"] == "Bearer service"
        messages.append(json.loads(request.content))
        if len(messages) == 2:
            renewed.set()
        return httpx.Response(204)

    monkeypatch.setattr(
        presence, "_client", httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    monkeypatch.setattr(presence, "RENEW_SECONDS", 0.01)

    async def run():
        with presence.VoiceTracker(config(role), correlation):
            await asyncio.Future()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(renewed.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await presence.shutdown()
    assert all(msg["active"] for msg in messages[:-1])
    assert not messages[-1]["active"]
    assert len({msg["worker_id"] for msg in messages}) == 1
    assert {msg["correlation_id"] for msg in messages} == {correlation}
    assert not presence._pending


@pytest.mark.asyncio
async def test_outage_does_not_block_or_replace_pipeline_error(monkeypatch):
    attempted = asyncio.Event()

    async def respond(request):
        attempted.set()
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(
        presence, "_client", httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    runtime = Mock()
    monkeypatch.setattr(presence, "get_runtime", lambda: runtime)
    with (
        pytest.raises(ValueError, match="call error"),
        presence.VoiceTracker(config(), str(uuid4())),
    ):
        await asyncio.wait_for(attempted.wait(), 1)
        raise ValueError("call error")
    await presence.shutdown()
    assert runtime.mps_presence_failures.add.call_count == 2
    assert not presence._pending


def test_unmanaged_and_non_voice_do_not_start_tasks(monkeypatch):
    monkeypatch.setattr(presence, "_client", Mock())
    realtime = config("llm")
    realtime.is_realtime = True
    realtime.realtime = object()
    for model in [
        realtime,
        config("embeddings"),
        SimpleNamespace(managed_service_version=1),
    ]:
        with presence.VoiceTracker(model, str(uuid4())):
            assert not presence._pending
    with presence.VoiceTracker(config(), None):
        assert not presence._pending


@pytest.mark.asyncio
async def test_old_server_not_retried(monkeypatch):
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(404)

    monkeypatch.setattr(
        presence, "_client", httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    with presence.VoiceTracker(config(), str(uuid4())):
        await asyncio.wait_for(asyncio.gather(*presence._pending), timeout=1)
    await presence.shutdown()
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["llm", "tts"])
async def test_pre_call_switch_opens_one_lease_and_late_hook_cannot_reopen(
    monkeypatch, role
):
    messages = []
    started = asyncio.Event()

    async def respond(request):
        messages.append(json.loads(request.content))
        started.set()
        return httpx.Response(204)

    monkeypatch.setattr(
        presence, "_client", httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    with presence.VoiceTracker(config("embeddings"), str(uuid4())) as tracker:
        assert not presence._pending
        tracker.update(config(role))
        tracker.update(config(role))
        await asyncio.wait_for(started.wait(), 1)
        assert len(presence._pending) == 1
    tracker.update(config(role))
    await presence.shutdown()
    assert [msg["active"] for msg in messages] == [True, False]
    assert messages[0]["worker_id"] == messages[1]["worker_id"]


@pytest.mark.asyncio
async def test_transfers_follow_live_voice_providers(monkeypatch):
    reports = []

    async def report(client, stopped, correlation_id, key):
        reports.append(stopped)
        await stopped.wait()

    monkeypatch.setattr(presence, "_client", Mock())
    monkeypatch.setattr(presence, "_report", report)
    with presence.VoiceTracker(config("embeddings"), str(uuid4())) as tracker:
        # Destination STT settings do not replace the original transcriber.
        tracker.update(config("stt"))
        assert not presence._pending
        tracker.update(config("llm"))
        tracker.update(config("tts"))
        await asyncio.sleep(0)
        assert len(reports) == 1
        assert not reports[0].is_set()
        tracker.update(config("embeddings"))
        assert reports[0].is_set()
        tracker.update(config("tts"))
        await asyncio.sleep(0)
        assert len(reports) == 2
        assert not reports[1].is_set()
    assert reports[1].is_set()
    await asyncio.wait_for(asyncio.gather(*presence._pending), 1)

    with presence.VoiceTracker(config("stt"), str(uuid4())) as tracker:
        tracker.update(config("embeddings"))
        await asyncio.sleep(0)
        assert len(reports) == 3
        assert not reports[2].is_set()
    await asyncio.wait_for(asyncio.gather(*presence._pending), 1)
