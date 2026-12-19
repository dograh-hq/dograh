import asyncio
import os
from time import time
from uuid import uuid4

import pytest
from aiohttp import ClientSession
from arq import Retry, cron
from arq.worker import func
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.sdk.metrics import MeterProvider
from prometheus_client import CollectorRegistry, generate_latest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import create_async_engine

from api.db.metrics import DatabaseMetrics, MeasuredPool
from api.services.observability import worker


@pytest.fixture
def telemetry():
    registry = CollectorRegistry()
    reader = PrometheusMetricReader(
        registry=registry, disable_target_info=True, scope_info_enabled=False
    )
    provider = MeterProvider(metric_readers=[reader])
    try:
        yield provider.get_meter("test"), lambda: generate_latest(registry).decode()
    finally:
        provider.shutdown()


@pytest.mark.asyncio
async def test_pool_wait_and_failed_query(telemetry, setup_test_database):
    url = setup_test_database
    if not url.startswith("postgresql+asyncpg"):
        pytest.skip("requires asyncpg test database")
    meter, scrape = telemetry
    engine = create_async_engine(
        url,
        poolclass=MeasuredPool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.03,
        pool_pre_ping=True,
    )
    metrics = DatabaseMetrics(engine, meter)
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(text("select 1")) == 1
            with pytest.raises(PoolTimeout):
                await engine.connect()
            assert 'app_db_pool_connections{state="checked_out"} 1.0' in scrape()
            with pytest.raises(DBAPIError):
                await conn.execute(text("select 1/0 /* private */"))
        body = scrape()
        assert "private" not in body
        assert (
            'app_db_failures_total{operation="acquire",outcome="timeout"} 1.0' in body
        )
        assert 'app_db_failures_total{operation="query",outcome="error"} 1.0' in body
        assert (
            'app_db_duration_seconds_bucket{le="0.1",operation="acquire",outcome="ok"}'
            in body
        )
        for op, outcome in (
            ("acquire", "ok"),
            ("acquire", "timeout"),
            ("connect", "ok"),
            ("query", "ok"),
            ("query", "error"),
            ("transaction_before_finish", "ended"),
        ):
            assert (
                f'app_db_duration_seconds_count{{operation="{op}",outcome="{outcome}"}} 1.0'
                in body
            )
        assert 'app_db_pool_connections{state="checked_out"} 0.0' in body
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    "CREATE TEMP TABLE deferred_metrics_test (v int UNIQUE DEFERRABLE INITIALLY DEFERRED) ON COMMIT DROP"
                )
            )
            await conn.execute(
                text("INSERT INTO deferred_metrics_test VALUES (1), (1)")
            )
            with pytest.raises(DBAPIError):
                await conn.commit()
        assert (
            'app_db_failures_total{operation="transaction",outcome="error"} 1.0'
            in scrape()
        )
    finally:
        metrics.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_attempts(telemetry, monkeypatch):
    meter, scrape = telemetry

    async def job(ctx, error=None):
        if error:
            raise error
        return 42

    class Settings:
        functions = (job, func(job, max_tries=7))
        cron_jobs = (cron(job, minute=12),)

    monkeypatch.setenv("ENABLE_PROMETHEUS_METRICS", "true")
    monkeypatch.setenv("ARQ_METRICS_PORT", "0")
    monkeypatch.delenv("METRICS_SCRAPE_TOKEN", raising=False)
    worker.instrument(Settings)
    assert Settings.functions[0] is job
    monkeypatch.setenv("METRICS_SCRAPE_TOKEN", "test")
    worker.instrument(Settings)
    assert Settings.functions[1].max_tries == 7
    assert Settings.cron_jobs[0].minute == 12
    ctx = {"_worker_metrics": worker.WorkerMetrics(meter)}
    assert await Settings.cron_jobs[0].coroutine(ctx) == 42
    for exc in (Retry, ValueError, asyncio.CancelledError):
        with pytest.raises(exc):
            await Settings.functions[0](ctx, exc())
    body = scrape()
    assert "app_arq_running 0.0" in body
    for result in ("completed", "retry", "failed", "cancelled"):
        assert f'app_arq_attempts_total{{result="{result}"}} 1.0' in body
    assert "app_arq_execution_seconds_count 4.0" in body


@pytest.mark.asyncio
async def test_queue_and_listener(monkeypatch, telemetry):
    url = os.getenv("REDIS_URL")
    if not url:
        pytest.skip("requires test Redis")
    redis = Redis.from_url(url)
    key = "test:" + uuid4().hex
    monkeypatch.setattr(worker, "default_queue_name", key)
    monkeypatch.setattr(worker, "in_progress_key_prefix", key + ":")
    monkeypatch.setenv("ENABLE_PROMETHEUS_METRICS", "true")
    monkeypatch.setenv("ARQ_METRICS_PORT", "0")
    monkeypatch.setenv("ARQ_METRICS_HOST", "127.0.0.1")
    monkeypatch.setenv("METRICS_SCRAPE_TOKEN", " test\n")
    ctx = {"redis": redis}
    try:
        now = int(time() * 1000)
        await redis.zadd(
            key, {"busy": now - 90000, "waiting": now - 10000, "future": now + 60000}
        )
        await redis.set(key + ":busy", "1", ex=120)
        meter, scrape = telemetry
        metrics = worker.WorkerMetrics(meter)
        await metrics.sample(redis)
        assert metrics.values["due"] == 2
        assert 10 <= metrics.values["oldest_wait_seconds"] < 30
        body = scrape()
        for name in (
            "app_redis_command_seconds_total",
            "app_redis_command_calls_total",
            "app_redis_memory_used_bytes",
            "app_redis_evictions_total",
            "app_arq_due",
            "app_redis_ping_seconds_count",
        ):
            assert name in body
        metrics.updated -= 60
        assert "app_arq_due " not in scrape()
        await worker.start(ctx)
        port = ctx["_monitoring"][1].addresses[0][1]
        async with ClientSession() as client:
            url = f"http://127.0.0.1:{port}/metrics"
            async with client.get(url) as response:
                assert response.status == 403
            async with client.get(
                url, headers={"Authorization": "Bearer test"}
            ) as response:
                assert response.status == 200
                assert "app_arq_running" in await response.text()
    finally:
        await worker.stop(ctx)
        await redis.delete(key, key + ":busy")
        await redis.aclose()


@pytest.mark.asyncio
async def test_restricted_redis_preserves_queue(monkeypatch, telemetry):
    from unittest.mock import AsyncMock

    meter, scrape = telemetry
    metrics = worker.WorkerMetrics(meter)
    redis = AsyncMock()
    redis.info.side_effect = PermissionError
    monkeypatch.setattr(worker, "queue_snapshot", AsyncMock(return_value={"due": 5}))
    with pytest.raises(PermissionError):
        await metrics.sample(redis)
    assert "app_arq_due 5.0" in scrape()
    assert "app_redis_memory_used_bytes" not in scrape()


@pytest.mark.asyncio
async def test_failed_metrics_listener_does_not_block_jobs(monkeypatch):
    monkeypatch.setenv("ENABLE_PROMETHEUS_METRICS", "true")
    monkeypatch.setenv("METRICS_SCRAPE_TOKEN", "test")
    monkeypatch.setenv("ARQ_METRICS_PORT", "invalid")
    ctx = {}
    await worker.start(ctx)
    assert "_worker_metrics" not in ctx
    await worker.stop(ctx)
