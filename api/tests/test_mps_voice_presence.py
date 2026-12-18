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
        with presence.track(config(role), correlation):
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
        presence.track(config(), str(uuid4())),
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
        with presence.track(model, str(uuid4())):
            assert not presence._pending
    with presence.track(config(), None):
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
    with presence.track(config(), str(uuid4())):
        await asyncio.wait_for(asyncio.gather(*presence._pending), timeout=1)
    await presence.shutdown()
    assert len(requests) == 1
