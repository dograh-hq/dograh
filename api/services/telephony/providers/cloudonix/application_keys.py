"""Voice Application keys Cloudonix sends in ``x-cx-apikey``.

Cloudonix creates the key itself, usually while handling an application's first
call, so it cannot be stored when the configuration is set up. The configuration
keeps a copy of the domain's keys, replaced on save and whenever a request
arrives with a key that is not in it.
"""

from typing import Any
from urllib.parse import quote

import aiohttp
import redis.asyncio as aioredis
from loguru import logger

from api.constants import REDIS_URL

from .config import CLOUDONIX_API_BASE_URL

# Cloudonix is holding a live call open while this runs.
_LOOKUP_TIMEOUT = aiohttp.ClientTimeout(total=5)
# Unknown keys are caller-controlled, so bound the API calls they can cause.
_LOOKUPS_PER_WINDOW = 10
_LOOKUP_WINDOW_SECONDS = 60

_redis: aioredis.Redis | None = None


async def _get_redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    return _redis


async def allow_key_lookup(configuration_id: int) -> bool:
    """Whether this configuration may ask Cloudonix for its keys again now."""
    name = f"cloudonix:application-key-lookups:{configuration_id}"
    try:
        redis = await _get_redis()
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(name, 0, ex=_LOOKUP_WINDOW_SECONDS, nx=True)
            pipe.incr(name)
            _, count = await pipe.execute()
    except Exception as e:
        # Calls need Redis for a concurrency slot anyway, so nothing that would
        # have connected is lost by refusing an unbounded lookup.
        logger.warning(f"[Cloudonix] key lookup limiter unavailable: {e}")
        return False
    return count <= _LOOKUPS_PER_WINDOW


async def fetch_application_keys(
    bearer_token: str | None, domain_id: str | None
) -> list[dict[str, Any]] | None:
    """Active application keys on the domain, or ``None`` if they can't be read.

    Every application on the domain counts: a customer may bind a number to one
    other than the application Dograh stored.
    """
    if not bearer_token or not domain_id:
        return None
    endpoint = (
        f"{CLOUDONIX_API_BASE_URL}/customers/self/domains/"
        f"{quote(str(domain_id), safe='')}/apikeys"
    )
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json",
    }
    try:
        async with (
            aiohttp.ClientSession(timeout=_LOOKUP_TIMEOUT) as session,
            session.get(endpoint, headers=headers) as response,
        ):
            if response.status != 200:
                logger.warning(
                    f"[Cloudonix] listing keys for {domain_id} failed: "
                    f"HTTP {response.status}"
                )
                return None
            listed = await response.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as e:
        logger.warning(
            f"[Cloudonix] listing keys for {domain_id} failed: {type(e).__name__}"
        )
        return None

    if not isinstance(listed, list):
        logger.warning(f"[Cloudonix] unexpected key list for {domain_id}")
        return None
    return [
        {"application_id": item.get("applicationId"), "key": item["keyId"]}
        for item in listed
        if isinstance(item, dict)
        and item.get("type") == "application"
        and item.get("active") is True
        and isinstance(item.get("keyId"), str)
        and item["keyId"]
    ]
