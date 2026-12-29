"""ARQ worker configuration - setup logging before importing tasks"""

import asyncio
import contextlib
import ssl
from pathlib import Path
from urllib.parse import urlparse

from api.constants import DUE_JOB_SWEEP_INTERVAL_MINUTES, REDIS_URL

# Setup logging - this is now idempotent and safe to call multiple times
from api.logging_config import setup_logging
from api.tasks.function_names import FunctionNames

setup_logging()

# Now import ARQ and task dependencies
from arq import create_pool, cron
from arq.connections import ArqRedis, RedisSettings
from arq.worker import func
from loguru import logger
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.connection import parse_url
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from api.services.observability import worker as worker_metrics
from api.tasks.inline_models import migrate_inline_models

parsed_url = urlparse(REDIS_URL)

# Check if we're using TLS (rediss://)
use_ssl = parsed_url.scheme == "rediss"

# Create SSL context if using rediss://
ssl_context = None
if use_ssl:
    ssl_context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.CERT_NONE

# A Redis blip must not be fatal to the worker. arq's own loop has no
# ConnectionError handling: a dropped connection propagates out of
# ``Worker.main()``, ``Worker.run()`` then fails again inside its
# ``finally: close()``, and the process exits for good. That is how every arq
# worker in the cluster died on 2026-08-26 and stayed dead until restarted by
# hand -- nothing supervises them. Retrying inside the Redis client keeps a
# short outage (a service restart on the Redis host) from ever reaching arq.
# The budget below is roughly a minute of exponential backoff, which covers a
# restart while still surfacing a genuinely unreachable Redis.
_REDIS_RETRY = Retry(ExponentialBackoff(cap=10, base=0.1), retries=12)

REDIS_SETTINGS = RedisSettings(
    host=parsed_url.hostname or "localhost",
    port=parsed_url.port or 6379,
    password=parsed_url.password,
    # Resolve the DB index exactly as redis.from_url does (?db= query, then path).
    database=parse_url(REDIS_URL).get("db", 0),
    conn_timeout=10,
    retry=_REDIS_RETRY,
    retry_on_timeout=True,
    retry_on_error=[RedisConnectionError, RedisTimeoutError],
    ssl=use_ssl,
    ssl_ca_certs=None if not use_ssl else None,
    ssl_certfile=None,
    ssl_keyfile=None,
    ssl_check_hostname=False if use_ssl else None,
)

from api.services.campaign.campaign_call_dispatcher import CampaignCallDispatcher
from api.services.enterprise import enterprise
from api.services.entitlements import is_hosted
from api.services.pipecat.tracing_config import (
    handle_langfuse_sync,
    load_all_org_langfuse_credentials,
)
from api.services.product_updates import sync_product_updates
from api.services.worker_sync.manager import WorkerSyncManager
from api.services.worker_sync.protocol import WorkerSyncEventType
from api.tasks.campaign_tasks import (
    process_campaign_batch,
    sync_campaign_source,
)
from api.tasks.knowledge_base_processing import process_knowledge_base_document
from api.tasks.managed_calls import RETRY_DELAYS, settle_managed_call
from api.tasks.managed_rentals import sync_managed_rentals
from api.tasks.run_integrations import run_integrations_post_workflow_run
from api.tasks.text_chat_completion import finalize_completed_text_chat
from api.tasks.text_chat_inactivity import (
    complete_inactive_text_chat_session,
    sweep_inactive_text_chat_sessions,
)
from api.tasks.voice_recovery import sweep_abandoned_voice_runs
from api.tasks.webhook_delivery import deliver_webhook, sweep_webhook_deliveries
from api.tasks.workflow_builder import (
    process_builder_run,
    sweep_builder_checkpoints,
    sweep_builder_runs,
)
from api.tasks.workflow_completion import (
    process_workflow_completion,
    sweep_workflow_completions,
)

# Touched from the worker's event loop; the liveness probe fails when it goes
# stale. A process that only exists is not alive: on 2026-12-05 every worker's
# loop had exited while the process sat in interpreter shutdown for hours,
# and a check of PID 1's command line kept reporting the pods healthy.
HEARTBEAT_PATH = Path("/tmp/dograh-arq-worker.heartbeat")
HEARTBEAT_INTERVAL_SECONDS = 10


async def _beat(path: Path, interval: float) -> None:
    while True:
        try:
            path.touch()
        except OSError:
            logger.exception("Could not write the worker heartbeat")
        await asyncio.sleep(interval)


async def startup(ctx: dict) -> None:
    """Route post-call spans to each org's own Langfuse project, as the API
    does, then start the heartbeat.

    Without the org exporters, spans from an org that connected its own
    Langfuse export to Dograh's project under that org's trace ids. It
    subscribes to credential changes before loading them, so a change made
    during startup is not missed. Failures are logged rather than raised:
    tracing must never stop the worker. The heartbeat starts last, so a worker
    that hangs here never reports itself alive.
    """
    sync_manager = WorkerSyncManager(REDIS_URL)
    sync_manager.register(
        WorkerSyncEventType.LANGFUSE_CREDENTIALS, handle_langfuse_sync
    )
    try:
        await sync_manager.start()
        ctx["worker_sync_manager"] = sync_manager
    except Exception:
        logger.exception(
            "Failed to start worker sync; Langfuse credential changes apply on restart"
        )
    try:
        await load_all_org_langfuse_credentials()
    except Exception:
        logger.exception("Failed to load org Langfuse credentials")
    await worker_metrics.start(ctx)
    ctx["heartbeat"] = asyncio.create_task(
        _beat(HEARTBEAT_PATH, HEARTBEAT_INTERVAL_SECONDS)
    )


async def shutdown(ctx: dict) -> None:
    try:
        try:
            await worker_metrics.stop(ctx)
        except Exception as exc:  # noqa: BLE001 - remaining shutdown hooks must run
            logger.warning("ARQ metrics shutdown failed: {}", type(exc).__name__)
        sync_manager = ctx.get("worker_sync_manager")
        if sync_manager:
            await sync_manager.stop()
    finally:
        heartbeat = ctx.get("heartbeat")
        if heartbeat:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat


async def sweep_due_jobs(ctx):
    """Re-enqueue due webhooks and inactive chats on the same five-minute tick.

    Each queue keeps its own query, cursor and job IDs. Wait for both before
    surfacing errors to ARQ so one failed queue cannot cancel the other.
    """
    results = await asyncio.gather(
        sweep_webhook_deliveries(ctx),
        sweep_inactive_text_chat_sessions(ctx),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, asyncio.CancelledError):
            raise result
    errors = [result for result in results if isinstance(result, Exception)]
    if errors:
        raise ExceptionGroup("Failed to enqueue due jobs", errors)


class WorkerSettings:
    on_startup = startup
    on_shutdown = shutdown
    functions = [
        func(
            settle_managed_call,
            max_tries=len(RETRY_DELAYS) + 1,
            timeout=60,
            # Deduplicate in-flight jobs only. A later callback may recover
            # a failed attempt. MPS deduplicates debits by carrier call ID.
            keep_result=0,
        ),
        *enterprise().worker_functions,
        func(process_builder_run, timeout=900),
        run_integrations_post_workflow_run,
        func(process_workflow_completion, timeout=300),
        sync_campaign_source,
        # Same deadline the dispatcher budgets its batch phases against.
        func(
            process_campaign_batch,
            timeout=CampaignCallDispatcher.BATCH_JOB_TIMEOUT,
        ),
        process_knowledge_base_document,
        deliver_webhook,
        complete_inactive_text_chat_session,
        finalize_completed_text_chat,
    ]
    cron_jobs = [
        cron(
            sync_product_updates,
            hour=None if is_hosted() else {0, 12},
            minute=set(range(0, 60, 5)) if is_hosted() else 17,
            run_at_startup=True,
            timeout=30,
        ),
        cron(
            migrate_inline_models,
            minute={0, 15, 30, 45},
            second=10,
            run_at_startup=True,
            timeout=840,
        ),
        cron(sync_managed_rentals, minute=set(range(0, 60, 5)), second=45, timeout=240),
        *enterprise().cron_jobs,
        cron(sweep_builder_runs, minute=set(range(60)), second=45, run_at_startup=True),
        cron(sweep_builder_checkpoints, hour=3, minute=20),
        cron(
            sweep_abandoned_voice_runs,
            minute=set(range(0, 60, 5)),
            second=20,
            timeout=150,
        ),
        cron(
            sweep_workflow_completions,
            minute=set(range(0, 60, 15)),
            second=15,
            run_at_startup=True,
        ),
        cron(
            sweep_due_jobs,
            minute=set(range(0, 60, DUE_JOB_SWEEP_INTERVAL_MINUTES)),
            # Preserve the chat sweep's tick across deployment. Its maximum
            # timeout leaves exactly one interval within the lookback window.
            second=30,
            run_at_startup=True,
        ),
    ]
    redis_settings = REDIS_SETTINGS
    max_jobs = 10


worker_metrics.instrument(WorkerSettings)

LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    # --- Handlers ---
    "handlers": {
        "console": {  # everything goes to stdout
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "level": "WARNING",  # only WARNING and above
            "formatter": "simple",
        },
    },
    # --- Formatters (optional) ---
    "formatters": {
        "simple": {
            "format": "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        },
    },
    # --- Root logger ---
    "root": {
        "handlers": ["console"],
        "level": "WARNING",
    },
    # --- Optionally silence Arq itself explicitly ---
    "loggers": {
        "arq": {  # arq.* loggers
            "level": "WARNING",
            "handlers": ["console"],
            "propagate": False,
        },
    },
}


_redis_pool: ArqRedis | None = None


async def get_arq_redis() -> ArqRedis:
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = await create_pool(REDIS_SETTINGS)
    return _redis_pool


async def enqueue_job(function_name: FunctionNames, *args, **kwargs):
    redis = await get_arq_redis()
    # kwargs forwards ARQ job options (e.g. _job_id, _defer_by) used for
    # deterministic, backed-off webhook delivery retries.
    return await redis.enqueue_job(function_name, *args, **kwargs)
