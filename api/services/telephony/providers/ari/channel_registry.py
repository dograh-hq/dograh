"""Which workflow run an ARI channel belongs to.

Origination happens wherever the call was dispatched from - a campaign worker,
an API request - while ARI's events arrive in the ari_manager process. The two
share nothing but Redis, so the mapping lives there.

The provider assigns a channel ID and registers it before sending the originate
request. A rejected or busy call can be destroyed before the HTTP response and
never enter Stasis, so registering at either of those later points can miss the
event that releases its concurrency slot and finalizes its workflow run.

Explicit origination errors remove the mapping. Transport failures leave it
until destruction or expiry because Asterisk may have accepted the call.
"""

from __future__ import annotations

import uuid

import redis.asyncio as aioredis
from loguru import logger

from api.constants import REDIS_URL

CHANNEL_KEY_PREFIX = "ari:channel:"

# Long enough to outlive any call, short enough that a mapping whose teardown
# never ran cannot accumulate. Cleanup deletes the key; this is the backstop.
CHANNEL_KEY_TTL = 3600

_redis_client: aioredis.Redis | None = None


async def _get_redis() -> aioredis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = await aioredis.from_url(REDIS_URL, decode_responses=True)
    return _redis_client


def _outbound_prefix(configuration_id: int) -> str:
    return f"dograh-call-{configuration_id}-"


def new_outbound_channel_id(configuration_id: int) -> str:
    """Include the originating configuration in the ID we give Asterisk."""
    if not configuration_id:
        raise ValueError("ARI origination requires a telephony configuration ID")
    return f"{_outbound_prefix(configuration_id)}{uuid.uuid4()}"


def channel_key(configuration_id: int, channel_id: str) -> str:
    # During rolling upgrades the previous manager reads ari:channel:{channel_id}.
    # Our outbound IDs already carry the scope, so both versions can use one
    # key. Never accept another configuration's prefix as our own.
    if configuration_id and channel_id.startswith(_outbound_prefix(configuration_id)):
        return f"{CHANNEL_KEY_PREFIX}{channel_id}"
    return f"{CHANNEL_KEY_PREFIX}{configuration_id}:{channel_id}"


async def mapped_run_id(redis, configuration_id: int, channel_id: str) -> str | None:
    """Read the scoped index first. The caller must verify the run's ownership."""
    key = channel_key(configuration_id, channel_id)
    run_id = await redis.get(key)
    legacy_key = f"{CHANNEL_KEY_PREFIX}{channel_id}"
    if not run_id and key != legacy_key:
        run_id = await redis.get(legacy_key)
    return run_id if run_id and str(run_id).isdigit() else None


def channel_legs(ctx: dict) -> tuple[str | None, ...]:
    return (
        ctx.get("call_id"),
        ctx.get("ext_channel_id"),
        ctx.get("transfer_caller_channel_id"),
        ctx.get("transfer_destination_channel_id"),
    )


async def legacy_channel_matches(
    run, organization_id: int, configuration_id: int, channel_id: str
) -> bool:
    """Check a mapped channel for a workspace-scoped ARI run predating config IDs."""
    from api.db import db_client

    legs = channel_legs(run.gathered_context or {})
    if channel_id not in legs:
        # The previous worker registered dograh-call-{uuid} before dialing.
        # Busy calls can be destroyed before any leg is persisted.
        if (
            any(legs)
            or run.call_type != "outbound"
            or not channel_id.startswith("dograh-call-")
        ):
            return False
        try:
            uuid.UUID(channel_id.removeprefix("dograh-call-"))
        except ValueError:
            return False

    # PBX-local IDs can collide. Even a now-inactive configuration may have
    # owned this call, so never guess between multiple configurations.
    configs = await db_client.list_telephony_configurations_by_provider(
        organization_id, "ari", active_only=False
    )
    return len(configs) == 1 and configs[0].id == configuration_id


async def register_channel(
    channel_id: str, workflow_run_id: int | str | None, configuration_id: int
) -> None:
    """Record that ``channel_id`` belongs to ``workflow_run_id``.

    Failure is logged rather than raised: losing the mapping costs a delayed
    cleanup, whereas failing the call costs the call.
    """
    if not channel_id or workflow_run_id is None:
        return
    try:
        client = await _get_redis()
        await client.set(
            channel_key(configuration_id, channel_id),
            str(workflow_run_id),
            ex=CHANNEL_KEY_TTL,
        )
    except Exception as e:
        logger.warning(
            f"[ARI] Could not register channel {channel_id} for workflow run "
            f"{workflow_run_id}: {e}. Cleanup falls back to the stale sweep."
        )


async def unregister_channel(channel_id: str, configuration_id: int) -> None:
    """Remove a rejected origination's mapping without masking its error."""
    try:
        client = await _get_redis()
        await client.delete(channel_key(configuration_id, channel_id))
    except Exception as e:
        logger.warning(
            f"[ARI] Could not unregister channel {channel_id}: {e}. "
            "The mapping will expire."
        )
