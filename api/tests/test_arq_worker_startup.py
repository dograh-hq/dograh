"""ARQ worker lifecycle: heartbeat, and per-org Langfuse routing as the API does."""

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from api.services.pipecat.tracing_config import handle_langfuse_sync
from api.services.worker_sync.protocol import WorkerSyncEventType
from api.tasks import arq as arq_worker


class SyncManager:
    def __init__(self, order, fail_start=False):
        self.handlers = {}
        self.order = order
        self.fail_start = fail_start
        self.stopped = False

    def register(self, event_type, handler):
        self.handlers[event_type] = handler

    async def start(self):
        self.order.append("subscribe")
        if self.fail_start:
            raise ConnectionError("redis unavailable")

    async def stop(self):
        self.stopped = True


def install(monkeypatch, *, load_error=None, fail_start=False):
    order = []

    async def load():
        order.append("load")
        if load_error:
            raise load_error

    monkeypatch.setattr(
        arq_worker, "HEARTBEAT_PATH", Path(tempfile.mkdtemp()) / "heartbeat"
    )
    manager = SyncManager(order, fail_start=fail_start)
    monkeypatch.setattr(arq_worker, "load_all_org_langfuse_credentials", load)
    monkeypatch.setattr(arq_worker, "WorkerSyncManager", lambda _url: manager)
    return order, manager


def test_worker_settings_install_lifecycle_hooks():
    assert arq_worker.WorkerSettings.on_startup is arq_worker.startup
    assert arq_worker.WorkerSettings.on_shutdown is arq_worker.shutdown


@pytest.mark.asyncio
async def test_startup_follows_changes_before_loading_org_exporters(monkeypatch):
    order, manager = install(monkeypatch)
    ctx = {}
    await arq_worker.startup(ctx)
    # Subscribed first, so a change committed during the load is still heard.
    assert order == ["subscribe", "load"]
    assert manager.handlers == {
        WorkerSyncEventType.LANGFUSE_CREDENTIALS: handle_langfuse_sync
    }
    await arq_worker.shutdown(ctx)
    assert manager.stopped


@pytest.mark.asyncio
async def test_tracing_failures_do_not_stop_the_worker(monkeypatch):
    order, manager = install(
        monkeypatch, load_error=RuntimeError("db unavailable"), fail_start=True
    )
    ctx = {}
    await arq_worker.startup(ctx)
    assert order == ["subscribe", "load"]
    assert "worker_sync_manager" not in ctx
    await arq_worker.shutdown(ctx)
    assert not manager.stopped


@pytest.mark.asyncio
async def test_heartbeat_refreshes_until_shutdown(monkeypatch):
    install(monkeypatch)
    monkeypatch.setattr(arq_worker, "HEARTBEAT_INTERVAL_SECONDS", 0.05)
    heartbeat = arq_worker.HEARTBEAT_PATH
    ctx = {}
    await arq_worker.startup(ctx)
    try:
        await asyncio.sleep(0.01)
        assert heartbeat.exists()
        os.utime(heartbeat, (0, 0))
        await asyncio.sleep(0.2)
        assert heartbeat.stat().st_mtime > 0
    finally:
        await arq_worker.shutdown(ctx)
    assert ctx["heartbeat"].done()
    os.utime(heartbeat, (0, 0))
    await asyncio.sleep(0.2)
    # Nothing refreshes it once the worker's loop is gone: the probe goes stale.
    assert heartbeat.stat().st_mtime == 0


@pytest.mark.asyncio
async def test_metrics_shutdown_error_does_not_skip_worker_shutdown(monkeypatch):
    async def fail(ctx):
        raise RuntimeError("metrics teardown")

    _, manager = install(monkeypatch)
    monkeypatch.setattr(arq_worker.worker_metrics, "stop", fail)
    ctx = {}
    await arq_worker.startup(ctx)
    await arq_worker.shutdown(ctx)
    assert manager.stopped
    assert ctx["heartbeat"].done()
