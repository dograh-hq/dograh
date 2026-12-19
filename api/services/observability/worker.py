"""Opt-in worker metrics. No Redis or database I/O on the scrape path."""

import asyncio
import os
import secrets
from contextlib import AsyncExitStack, suppress
from dataclasses import replace
from functools import wraps
from time import monotonic, time

from arq import Retry
from arq.constants import default_queue_name, in_progress_key_prefix
from arq.worker import RetryJob
from loguru import logger
from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider

from api.db.metrics import SECONDS

# More than the maximum simultaneous jobs in either production deployment.
# Never scan an unbounded queue or deserialize job bodies.
WINDOW = 128
INTERVAL = 15
COMMANDS = ("get", "set", "eval", "evalsha", "zadd", "zrangebyscore", "exists")
INFO_FIELDS = {
    "memory": {
        "used_memory": "memory_used_bytes",
        "maxmemory": "memory_limit_bytes",
        "mem_fragmentation_ratio": "fragmentation_ratio",
    },
    "clients": {"connected_clients": "clients", "blocked_clients": "blocked_clients"},
    "stats": {
        "evicted_keys": "evictions",
        "expired_keys": "expirations",
        "total_commands_processed": "commands",
        "keyspace_hits": "hits",
        "keyspace_misses": "misses",
    },
}


async def queue_snapshot(redis):
    now = int(time() * 1000)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.zcount(default_queue_name, "-inf", now)
        pipe.zrangebyscore(
            default_queue_name, "-inf", now, start=0, num=WINDOW, withscores=True
        )
        due, head = await pipe.execute()
    if not head:
        return {"due": due, "oldest_wait_seconds": 0}
    async with redis.pipeline(transaction=False) as pipe:
        for job_id, _ in head:
            if isinstance(job_id, bytes):
                job_id = job_id.decode()
            pipe.exists(in_progress_key_prefix + job_id)
        running = await pipe.execute()
    values = {"due": due}
    for (_, score), busy in zip(head, running, strict=True):
        if not busy:
            values["oldest_wait_seconds"] = max(0, (now - score) / 1000)
            break
    else:
        if due <= len(head):
            values["oldest_wait_seconds"] = 0
    return values


class WorkerMetrics:
    def __init__(self, meter):
        self.values = {}
        self.updated = 0
        self.jobs = meter.create_counter("app_arq_attempts")
        self.running = meter.create_up_down_counter("app_arq_running")
        self.running.add(0)
        for result in ("completed", "failed", "retry", "cancelled"):
            self.jobs.add(0, {"result": result})
        self.duration = meter.create_histogram(
            "app_arq_execution",
            unit="s",
            explicit_bucket_boundaries_advisory=(*SECONDS, 120, 300, 900),
        )
        self.latency = meter.create_histogram(
            "app_redis_ping", unit="s", explicit_bucket_boundaries_advisory=SECONDS
        )
        self.errors = meter.create_counter("app_redis_probe_errors")
        self.errors.add(0)
        for field in ("due", "oldest_wait_seconds"):
            meter.create_observable_gauge(
                f"app_arq_{field}", callbacks=[self.callback(field)]
            )
        for section, fields in INFO_FIELDS.items():
            create = (
                meter.create_observable_counter
                if section == "stats"
                else meter.create_observable_gauge
            )
            for name in fields.values():
                create(f"app_redis_{name}", callbacks=[self.callback(name)])

        for name in ("command_calls", "command_seconds"):
            meter.create_observable_counter(
                f"app_redis_{name}", callbacks=[self.command_callback(name)]
            )

    def command_callback(self, name):
        def observe(_options):
            if monotonic() - self.updated < 2 * INTERVAL:
                for command, value in self.values.get(name, {}).items():
                    yield Observation(value, {"command": command})

        return observe

    def callback(self, name):
        def observe(_options):
            values = self.values
            if monotonic() - self.updated < 2 * INTERVAL and name in values:
                yield Observation(values[name])

        return observe

    async def sample(self, redis):
        start = monotonic()
        await redis.ping()
        self.latency.record(monotonic() - start)
        queue = await queue_snapshot(redis)
        # Restricted Redis users may not be allowed INFO. Preserve queue samples.
        values = {}
        try:
            for section, fields in INFO_FIELDS.items():
                info = await redis.info(section)
                for key, name in fields.items():
                    if key in info:
                        values[name] = float(info[key])
            commands = await redis.info("commandstats")
            for command in COMMANDS:
                stats = commands.get("cmdstat_" + command)
                if stats:
                    values.setdefault("command_calls", {})[command] = stats["calls"]
                    values.setdefault("command_seconds", {})[command] = (
                        stats["usec"] / 1e6
                    )
        finally:
            self.values = {**queue, **values}
            self.updated = monotonic()

    async def poll(self, redis):
        while True:
            try:
                async with asyncio.timeout(3):
                    await self.sample(redis)
            except Exception:  # noqa: BLE001 - keep polling after provider errors
                self.errors.add(1)
            await asyncio.sleep(INTERVAL)


def track(fn):
    @wraps(fn)
    async def wrapped(ctx, *args, **kwargs):
        metrics = ctx.get("_worker_metrics")
        if metrics is None:
            return await fn(ctx, *args, **kwargs)
        start = monotonic()
        metrics.running.add(1)
        result = "failed"
        try:
            value = await fn(ctx, *args, **kwargs)
            result = "completed"
            return value
        except (Retry, RetryJob):
            result = "retry"
            raise
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        finally:
            metrics.running.add(-1)
            metrics.jobs.add(1, {"result": result})
            metrics.duration.record(monotonic() - start)

    return wrapped


def enabled():
    return (
        os.getenv("ENABLE_PROMETHEUS_METRICS", "").lower() == "true"
        and bool(os.getenv("METRICS_SCRAPE_TOKEN", "").strip())
        and bool(os.getenv("ARQ_METRICS_PORT"))
    )


def instrument(settings):
    if enabled():
        for key in ("functions", "cron_jobs"):
            items = getattr(settings, key)
            setattr(
                settings,
                key,
                [
                    replace(item, coroutine=track(item.coroutine))
                    if hasattr(item, "coroutine")
                    else track(item)
                    for item in items
                ],
            )


async def start(ctx):
    if not enabled():
        return
    from aiohttp import web
    from opentelemetry.exporter.prometheus import PrometheusMetricReader
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        CollectorRegistry,
        generate_latest,
    )

    from api.db import db_client

    token = os.environ["METRICS_SCRAPE_TOKEN"].strip().encode()
    registry = CollectorRegistry()
    lock = asyncio.Lock()

    async def scrape(request):
        if "X-Forwarded-For" in request.headers:
            raise web.HTTPNotFound()
        parts = request.headers.get("Authorization", "").split()
        if (
            len(parts) != 2
            or parts[0].lower() != "bearer"
            or not secrets.compare_digest(parts[1].encode(), token)
        ):
            raise web.HTTPForbidden()
        async with lock:
            body = await asyncio.to_thread(generate_latest, registry)
        return web.Response(
            body=body,
            headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"},
        )

    app = web.Application()
    app.router.add_get("/metrics", scrape)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
    provider = database = None
    try:
        await runner.setup()
        port = int(os.environ["ARQ_METRICS_PORT"])
        await web.TCPSite(
            runner, os.getenv("ARQ_METRICS_HOST", "127.0.0.1"), port
        ).start()
        provider = MeterProvider(
            metric_readers=[
                PrometheusMetricReader(
                    registry=registry,
                    disable_target_info=True,
                    scope_info_enabled=False,
                )
            ]
        )
        meter = provider.get_meter("worker")
        metrics = WorkerMetrics(meter)
        database = db_client.instrument_database(meter)
        task = asyncio.create_task(metrics.poll(ctx["redis"]))
    except Exception as exc:  # noqa: BLE001 - telemetry must not block job startup
        await runner.cleanup()
        if database is not None:
            database.close()
        if provider is not None:
            provider.shutdown()
        logger.warning("ARQ metrics unavailable: {}", type(exc).__name__)
        return
    ctx["_worker_metrics"] = metrics
    ctx["_monitoring"] = (task, runner, database, provider)


async def stop(ctx):
    state = ctx.pop("_monitoring", None)
    if state:
        task, runner, database, provider = state
        ctx.pop("_worker_metrics", None)
        async with AsyncExitStack() as cleanup:
            cleanup.callback(provider.shutdown)
            cleanup.callback(database.close)
            cleanup.push_async_callback(runner.cleanup)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
