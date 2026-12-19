"""Report managed voice lifetimes independently of model connections and turns."""

import asyncio
from uuid import uuid4

import httpx
from loguru import logger

from api.constants import MPS_API_URL
from api.services.managed_model_services import (
    get_dograh_service_api_key,
    uses_managed_voice_services,
)
from api.services.observability.metrics import get_runtime

# MPS expires a lease after 60s. A missed renewal must not interrupt audio.
RENEW_SECONDS = 20
_client: httpx.AsyncClient | None = None
_pending: set[asyncio.Task] = set()


def start():
    """Create the shared HTTP pool before the worker accepts calls."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=2, follow_redirects=False)


def _failure():
    if runtime := get_runtime():
        runtime.mps_presence_failures.add(1)


async def _report(
    client: httpx.AsyncClient, stopped: asyncio.Event, correlation_id: str, key: str
):
    payload = {"correlation_id": correlation_id, "worker_id": str(uuid4())}
    warned = False
    while True:
        active = not stopped.is_set()
        try:
            async with asyncio.timeout(3):
                response = await client.post(
                    f"{MPS_API_URL.rstrip('/')}/api/v1/voice/presence",
                    headers={"Authorization": f"Bearer {key}"},
                    json={**payload, "active": active},
                )
            if response.status_code in (404, 405):
                # Older MPS and deployments with collection disabled.
                _failure()
                return
            response.raise_for_status()
            warned = False
        except (httpx.HTTPError, TimeoutError) as exc:
            _failure()
            if not warned:
                # Exception text and URLs can contain sensitive request data.
                reason = (
                    f"HTTP {exc.response.status_code}"
                    if isinstance(exc, httpx.HTTPStatusError)
                    else type(exc).__name__
                )
                logger.warning(
                    "Could not report managed voice presence to MPS: {}", reason
                )
                warned = True
        if not active:
            return
        try:
            await asyncio.wait_for(stopped.wait(), timeout=RENEW_SECONDS)
        except TimeoutError:
            pass


class VoiceTracker:
    """Track managed voice across the initial agent and committed transfers."""

    def __init__(self, config, correlation_id: str | None):
        self.initial_config = config
        self.correlation_id = correlation_id
        self.stopped: asyncio.Event | None = None
        self.active = False

    def __enter__(self):
        self.active = True
        self.update(self.initial_config)
        return self

    def update(self, config):
        # A late hook must never reopen a lease after the runner has exited.
        if not self.active or _client is None or not self.correlation_id:
            return
        if not uses_managed_voice_services(config, call_config=self.initial_config):
            self._stop()
            return
        if self.stopped is not None:
            return
        key = get_dograh_service_api_key(config)
        if not key:
            return
        self.stopped = asyncio.Event()
        task = asyncio.create_task(
            _report(_client, self.stopped, self.correlation_id, key)
        )
        _pending.add(task)
        task.add_done_callback(_pending.discard)

    def _stop(self):
        if self.stopped is not None:
            self.stopped.set()
            self.stopped = None

    def __exit__(self, *exc):
        self.active = False
        self._stop()


async def shutdown():
    global _client
    if _pending:
        _, remaining = await asyncio.wait(tuple(_pending), timeout=4)
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)
    if _client is not None:
        await _client.aclose()
        _client = None
