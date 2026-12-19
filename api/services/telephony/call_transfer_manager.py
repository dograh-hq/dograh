"""Redis-based transfer event coordination service

Handles transfer event publishing, subscription, and context storage
"""

import asyncio
import time
from typing import Dict, Optional

import redis.asyncio as aioredis
from loguru import logger
from redis.exceptions import RedisError

from api.constants import REDIS_URL
from api.services.telephony.transfer_event_protocol import (
    TransferContext,
    TransferEvent,
    TransferEventType,
    TransferRedisChannels,
)


class CallTransferManager:
    """Manages call transfer events and context storage using Redis."""

    def __init__(self, redis_client: Optional[aioredis.Redis] = None):
        self._redis_client = redis_client
        self._pubsub_connections: Dict[str, aioredis.client.PubSub] = {}

    async def _get_redis(self) -> aioredis.Redis:
        """Get Redis client instance."""
        if not self._redis_client:
            self._redis_client = await aioredis.from_url(
                REDIS_URL, decode_responses=True
            )
        return self._redis_client

    async def store_transfer_context(
        self, context: TransferContext, ttl: int = 300
    ) -> None:
        """Store transfer context in Redis with TTL.

        Args:
            context: Transfer context data
            ttl: Time to live in seconds (default 5 minutes)
        """
        try:
            redis = await self._get_redis()
            key = TransferRedisChannels.transfer_context_key(context.transfer_id)
            await redis.setex(key, ttl, context.to_json())
            if context.original_call_sid:
                index_key = TransferRedisChannels.transfer_context_by_call_sid_key(
                    context.original_call_sid
                )
                await redis.setex(index_key, ttl, context.transfer_id)
            logger.debug(f"Stored transfer context for {context.transfer_id}")
        except Exception as e:
            logger.error(f"Failed to store transfer context: {e}")

    async def get_transfer_context(self, transfer_id: str) -> Optional[TransferContext]:
        """Retrieve transfer context from Redis.

        Args:
            transfer_id: Transfer identifier

        Returns:
            Transfer context if found, None otherwise
        """
        try:
            redis = await self._get_redis()
            key = TransferRedisChannels.transfer_context_key(transfer_id)
            data = await redis.get(key)
            if data:
                return TransferContext.from_json(data)
            return None
        except Exception as e:
            logger.error(f"Failed to get transfer context: {e}")
            return None

    async def claim_transfer_step(
        self, transfer_id: str, step: str, ttl: int = 300
    ) -> bool:
        """Atomically claim a one-time transfer step.

        Provider callbacks may be retried. ``True`` means this worker is the
        first one handling the step; subsequent deliveries return ``False``.
        """
        redis = await self._get_redis()
        key = TransferRedisChannels.transfer_step_key(transfer_id, step)
        return bool(await redis.set(key, "1", ex=ttl, nx=True))

    async def remove_transfer_context(self, transfer_id: str) -> None:
        """Remove transfer context from Redis.

        Args:
            transfer_id: Transfer identifier
        """
        try:
            redis = await self._get_redis()
            context = await self.get_transfer_context(transfer_id)
            key = TransferRedisChannels.transfer_context_key(transfer_id)
            if context and context.original_call_sid:
                index_key = TransferRedisChannels.transfer_context_by_call_sid_key(
                    context.original_call_sid
                )
                await redis.delete(key, index_key)
            else:
                await redis.delete(key)
            logger.debug(f"Removed transfer context for {transfer_id}")
        except Exception as e:
            logger.error(f"Failed to remove transfer context: {e}")

    async def store_transfer_channel_mapping(
        self, channel_id: str, transfer_id: str
    ) -> None:
        """Store channel->transfer mapping in Redis for event correlation.

        Args:
            channel_id: ARI channel ID
            transfer_id: Transfer identifier
        """
        try:
            redis = await self._get_redis()
            await redis.setex(
                f"ari:transfer_channel:{channel_id}", 300, transfer_id
            )  # 5 minute TTL
            logger.debug(
                f"[Transfer Manager] Stored channel mapping: channel={channel_id}, transfer_id={transfer_id}"
            )
        except Exception as e:
            logger.error(
                f"[Transfer Manager] Error storing transfer channel mapping: {e}"
            )

    async def publish_transfer_event(
        self, event: TransferEvent, *, only_if_pending: bool = False
    ) -> TransferEvent | None:
        """Publish transfer event to Redis channel.

        Args:
            event: Transfer event to publish
            only_if_pending: Preserve an outcome that arrived before this event.

        Returns:
            The stored outcome, or None if Redis is unavailable.
        """
        try:
            # Add timestamp if not present
            if event.timestamp is None:
                event.timestamp = time.time()

            redis = await self._get_redis()
            channel = TransferRedisChannels.transfer_events(event.transfer_id)
            # A fast answer can arrive before the dialing worker subscribes.
            # Retain the event, then subscribe-before-read in the waiter below.
            result_key = f"transfer:result:{event.transfer_id}"
            if only_if_pending or event.type == TransferEventType.DESTINATION_ANSWERED:
                # Retries and out-of-order answer callbacks must not overwrite
                # a terminal failure (e.g. hangup during the introduction).
                if not await redis.set(result_key, event.to_json(), ex=300, nx=True):
                    return await self.get_transfer_result(event.transfer_id)
            else:
                await redis.setex(result_key, 300, event.to_json())
            await redis.publish(channel, event.to_json())
            logger.info(f"Published {event.type} event for {event.transfer_id}")
            return event
        except Exception as e:
            logger.error(f"Failed to publish transfer event: {e}")
            return None

    async def get_transfer_result(self, transfer_id: str) -> TransferEvent | None:
        try:
            redis = await self._get_redis()
            saved = await redis.get(f"transfer:result:{transfer_id}")
            return TransferEvent.from_json(saved) if saved else None
        except (RedisError, ValueError, TypeError) as error:
            logger.warning("Transfer result unavailable error={}", type(error).__name__)
            return None

    async def wait_for_transfer_completion(
        self, transfer_id: str, timeout_seconds: float = 30.0
    ) -> Optional[TransferEvent]:
        """Wait for transfer completion event using Redis pub/sub.

        Args:
            transfer_id: Transfer identifier to wait for
            timeout_seconds: Maximum time to wait

        Returns:
            Transfer completion event if received, None on timeout
        """
        channel = TransferRedisChannels.transfer_events(transfer_id)
        redis = await self._get_redis()
        pubsub = redis.pubsub()

        try:
            await pubsub.subscribe(channel)
            saved = await self.get_transfer_result(transfer_id)
            if saved:
                return saved
            logger.info(
                f"Waiting for transfer completion on {channel} (timeout: {timeout_seconds}s)"
            )

            # Wait for completion event with timeout
            async def wait_for_message():
                async for message in pubsub.listen():
                    if message["type"] == "message":
                        try:
                            event = TransferEvent.from_json(message["data"])
                            logger.info(
                                f"Received {event.type} event for {transfer_id}"
                            )

                            # Check if this is a completion event
                            if event.type in [
                                TransferEventType.DESTINATION_ANSWERED,
                                TransferEventType.TRANSFER_FAILED,
                            ]:
                                # A failure can supersede an answer while its
                                # earlier notification is still in flight.
                                return (
                                    await self.get_transfer_result(transfer_id) or event
                                )
                        except Exception as e:
                            logger.error(f"Failed to parse transfer event: {e}")
                            continue
                return None

            # Wait with timeout
            result = await asyncio.wait_for(wait_for_message(), timeout=timeout_seconds)
            return result

        except asyncio.TimeoutError:
            logger.debug(f"Transfer completion wait timed out for {transfer_id}")
            return None
        except Exception as e:
            logger.error(f"Error waiting for transfer completion: {e}")
            return None
        finally:
            try:
                await pubsub.unsubscribe(channel)
                await pubsub.close()
            except Exception as e:
                logger.error(f"Error closing pubsub connection: {e}")

    async def find_transfer_context_for_call(self, caller_channel_id: str):
        """Find the active transfer context for this caller channel.

        Resolves via the original_call_sid -> transfer_id secondary index
        (see store_transfer_context) instead of scanning the keyspace with
        ``KEYS transfer:context:*``.
        """
        try:
            redis = await self._get_redis()
            index_key = TransferRedisChannels.transfer_context_by_call_sid_key(
                caller_channel_id
            )
            transfer_id = await redis.get(index_key)
            if not transfer_id:
                return None

            context = await self.get_transfer_context(transfer_id)
            if context and context.original_call_sid == caller_channel_id:
                return context
            return None

        except Exception as e:
            logger.error(f"[ARI Transfer] Error finding transfer context: {e}")
            return None

    async def abort_transfer_if_caller_gone(
        self, context: TransferContext, provider
    ) -> bool:
        """Caller leg dropped while a transfer was in flight.

        If the destination has not yet answered, atomically claim the transfer
        as failed and cancel the orphaned destination leg, so it does not answer
        into an empty conference. ``provider`` supplies the leg-cancel primitive
        (``end_transfer_leg``) and is expected to have opted into cleanup.

        Returns True only when this call wins the pending-transfer claim -- the
        destination had not answered or failed yet -- so the run can record the
        ``caller_abandoned_during_transfer`` disposition. Returns False when a
        prior outcome already exists (answered, busy, no-answer) or Redis is
        unavailable, leaving that outcome untouched.
        """
        event = TransferEvent(
            type=TransferEventType.TRANSFER_FAILED,
            transfer_id=context.transfer_id,
            original_call_sid=context.original_call_sid,
            transfer_call_sid=context.call_sid,
            status="failed",
            action="transfer_failed",
            reason="caller_hangup",
        )
        claimed = await self.publish_transfer_event(event, only_if_pending=True)
        # Act only when THIS event won the pending claim. publish_transfer_event
        # returns the same object on a successful nx claim, and a different one
        # (the prior result) or None otherwise. A transfer that already answered
        # or failed (busy/no-answer), or a Redis error, must not be relabelled a
        # caller abandonment nor have its destination cancelled.
        if claimed is not event:
            return False

        # The transfer was still pending: the destination had not answered, so
        # cancel the orphaned leg. A leg dialed but not yet stored (call_sid
        # still None) is cancelled by the handler once its SID is known.
        if context.call_sid:
            try:
                await provider.end_transfer_leg(context.call_sid)
            except Exception as error:
                logger.warning(
                    "Caller-gone transfer cleanup failed error={}",
                    type(error).__name__,
                )
        return True

    async def handle_destination_completed(
        self, context: TransferContext, provider, destination_call_sid: str
    ) -> None:
        """Destination leg of a transfer reported ``completed``.

        Acts only on the destination leg we dialed. If the destination had
        answered, the caller was redirected into the conference, so a completed
        now may leave the caller alone -- hang it up (idempotent: after a normal
        bridge ``endConferenceOnExit`` already evicted the caller, so this is a
        harmless 404). If the destination completed before any answer was
        recorded (out-of-order delivery, or answered-then-instantly-dropped),
        record a terminal failure so a late answer callback cannot revive the
        transfer and send the caller into a dead conference.
        """
        # Act only on the destination leg we dialed. When its SID is not yet
        # stored -- the destination raced transfer_call's return, or the context
        # write failed -- trust the transfer_id-routed, signature-verified
        # callback instead of discarding it (which would leave a stranded caller).
        if context.call_sid and destination_call_sid != context.call_sid:
            return

        previous = await self.get_transfer_result(context.transfer_id)
        if previous is not None and previous.type == TransferEventType.DESTINATION_ANSWERED:
            if context.original_call_sid:
                try:
                    await provider.end_transfer_leg(context.original_call_sid)
                except Exception as error:
                    logger.warning(
                        "Stranded-caller cleanup failed error={}",
                        type(error).__name__,
                    )
        elif previous is None:
            # Block a late answer from reviving a transfer whose destination has
            # already gone. only_if_pending keeps a concurrent real answer safe.
            await self.publish_transfer_event(
                TransferEvent(
                    type=TransferEventType.TRANSFER_FAILED,
                    transfer_id=context.transfer_id,
                    original_call_sid=context.original_call_sid,
                    transfer_call_sid=context.call_sid,
                    status="failed",
                    action="transfer_failed",
                    reason="destination_completed",
                ),
                only_if_pending=True,
            )

    async def cleanup(self):
        """Clean up Redis connections."""
        try:
            # Close pubsub connections
            for pubsub in self._pubsub_connections.values():
                try:
                    await pubsub.close()
                except Exception:
                    pass
            self._pubsub_connections.clear()

            # Close main Redis connection
            if self._redis_client:
                await self._redis_client.close()
                self._redis_client = None
        except Exception as e:
            logger.error(f"Error during transfer coordinator cleanup: {e}")


# Global call transfer manager instance
_call_transfer_manager: Optional[CallTransferManager] = None


async def get_call_transfer_manager() -> CallTransferManager:
    """Get or create the global call transfer manager instance."""
    global _call_transfer_manager
    if not _call_transfer_manager:
        _call_transfer_manager = CallTransferManager()
    return _call_transfer_manager
