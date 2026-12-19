"""Transfer-stranding cleanup: caller-drop coordinator + disposition catalog.

Covers scenario #1 of the transfer-stranding fix: when the caller leg drops
while a conference transfer is in flight, the coordinator cancels the orphaned
destination leg only if the destination has not already answered. The
answer-vs-drop race is settled by the atomic ``only_if_pending`` claim.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from api.services.telephony.call_transfer_manager import CallTransferManager
from api.services.telephony.transfer_event_protocol import (
    TransferContext,
    TransferEvent,
    TransferEventType,
)
from api.services.workflow.disposition_codes import SYSTEM_DISPOSITION_CODES
from api.services.workflow.transfer_dispositions import (
    CALLER_ABANDONED_DURING_TRANSFER,
    TRANSFER_DESTINATION_DROPPED,
)


class FakeRedis:
    """Minimal async Redis stub covering the ops the manager uses."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def setex(self, key, ttl, value):
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def publish(self, channel, message):
        self.published.append((channel, message))
        return 1

    async def delete(self, *keys):
        for key in keys:
            self.store.pop(key, None)
        return len(keys)


def _provider():
    # The coordinator does not read supports_transfer_cleanup() -- that gate
    # lives at the call sites (event handler / route) -- so the stub only needs
    # the leg-cancel primitive.
    return SimpleNamespace(end_transfer_leg=AsyncMock())


def _context(call_sid: str | None = "dest-token"):
    return TransferContext(
        transfer_id="t-123",
        call_sid=call_sid,
        target_number="+15550000000",
        tool_uuid="tool-1",
        original_call_sid="caller-sid",
        conference_name="transfer-caller-sid",
        initiated_at=0.0,
        workflow_run_id=42,
    )


async def test_caller_gone_pre_answer_cancels_destination():
    manager = CallTransferManager(redis_client=FakeRedis())
    provider = _provider()

    aborted = await manager.abort_transfer_if_caller_gone(_context(), provider)

    assert aborted is True
    provider.end_transfer_leg.assert_awaited_once_with("dest-token")
    result = await manager.get_transfer_result("t-123")
    assert result is not None
    assert result.type == TransferEventType.TRANSFER_FAILED
    assert result.reason == "caller_hangup"


async def test_caller_gone_after_destination_answered_leaves_it_bridged():
    manager = CallTransferManager(redis_client=FakeRedis())
    # Destination already answered -> the result is claimed first.
    await manager.publish_transfer_event(
        TransferEvent(
            type=TransferEventType.DESTINATION_ANSWERED,
            transfer_id="t-123",
            original_call_sid="caller-sid",
        )
    )
    provider = _provider()

    aborted = await manager.abort_transfer_if_caller_gone(_context(), provider)

    assert aborted is False
    provider.end_transfer_leg.assert_not_awaited()
    # The answered outcome must survive the losing failure claim.
    result = await manager.get_transfer_result("t-123")
    assert result.type == TransferEventType.DESTINATION_ANSWERED


async def test_caller_gone_after_transfer_already_failed_is_noop():
    manager = CallTransferManager(redis_client=FakeRedis())
    # A prior terminal failure (e.g. destination busy) is already recorded; a
    # later caller hangup must not be relabelled a caller abandonment.
    await manager.publish_transfer_event(
        TransferEvent(
            type=TransferEventType.TRANSFER_FAILED,
            transfer_id="t-123",
            original_call_sid="caller-sid",
            reason="busy",
        ),
        only_if_pending=True,
    )
    provider = _provider()

    aborted = await manager.abort_transfer_if_caller_gone(_context(), provider)

    assert aborted is False
    provider.end_transfer_leg.assert_not_awaited()
    result = await manager.get_transfer_result("t-123")
    assert result.type == TransferEventType.TRANSFER_FAILED
    assert result.reason == "busy"


async def test_caller_gone_redis_error_is_noop():
    class BrokenRedis(FakeRedis):
        async def set(self, *args, **kwargs):
            raise RuntimeError("redis down")

    manager = CallTransferManager(redis_client=BrokenRedis())
    provider = _provider()

    aborted = await manager.abort_transfer_if_caller_gone(_context(), provider)

    assert aborted is False
    provider.end_transfer_leg.assert_not_awaited()


async def test_caller_gone_without_destination_sid_is_noop_cancel():
    manager = CallTransferManager(redis_client=FakeRedis())
    provider = _provider()

    aborted = await manager.abort_transfer_if_caller_gone(
        _context(call_sid=None), provider
    )

    assert aborted is True
    provider.end_transfer_leg.assert_not_awaited()


async def test_destination_completed_after_answer_hangs_up_caller():
    manager = CallTransferManager(redis_client=FakeRedis())
    await manager.publish_transfer_event(
        TransferEvent(
            type=TransferEventType.DESTINATION_ANSWERED,
            transfer_id="t-123",
            original_call_sid="caller-sid",
        )
    )
    provider = _provider()

    await manager.handle_destination_completed(_context(), provider, "dest-token")

    provider.end_transfer_leg.assert_awaited_once_with("caller-sid")


async def test_destination_completed_before_answer_blocks_revival():
    manager = CallTransferManager(redis_client=FakeRedis())
    provider = _provider()

    # No answer recorded yet: completed arrives first.
    await manager.handle_destination_completed(_context(), provider, "dest-token")

    provider.end_transfer_leg.assert_not_awaited()
    result = await manager.get_transfer_result("t-123")
    assert result.type == TransferEventType.TRANSFER_FAILED
    assert result.reason == "destination_completed"
    # A late answer can no longer win the claim.
    late = await manager.publish_transfer_event(
        TransferEvent(
            type=TransferEventType.DESTINATION_ANSWERED,
            transfer_id="t-123",
            original_call_sid="caller-sid",
        )
    )
    assert late.type == TransferEventType.TRANSFER_FAILED


async def test_destination_completed_acts_when_call_sid_not_yet_stored():
    # Destination raced transfer_call's return (or the context write failed), so
    # the dialed SID is not stored yet. The signature-verified, transfer_id-routed
    # callback must still be acted on, not discarded.
    manager = CallTransferManager(redis_client=FakeRedis())
    await manager.publish_transfer_event(
        TransferEvent(
            type=TransferEventType.DESTINATION_ANSWERED,
            transfer_id="t-123",
            original_call_sid="caller-sid",
        )
    )
    provider = _provider()

    await manager.handle_destination_completed(
        _context(call_sid=None), provider, "dest-token"
    )

    provider.end_transfer_leg.assert_awaited_once_with("caller-sid")


async def test_destination_completed_ignores_wrong_call_sid():
    manager = CallTransferManager(redis_client=FakeRedis())
    await manager.publish_transfer_event(
        TransferEvent(
            type=TransferEventType.DESTINATION_ANSWERED,
            transfer_id="t-123",
            original_call_sid="caller-sid",
        )
    )
    provider = _provider()

    await manager.handle_destination_completed(_context(), provider, "some-other-sid")

    provider.end_transfer_leg.assert_not_awaited()


async def test_destination_completed_after_failure_is_noop():
    manager = CallTransferManager(redis_client=FakeRedis())
    await manager.publish_transfer_event(
        TransferEvent(
            type=TransferEventType.TRANSFER_FAILED,
            transfer_id="t-123",
            original_call_sid="caller-sid",
            reason="no-answer",
        ),
        only_if_pending=True,
    )
    provider = _provider()

    await manager.handle_destination_completed(_context(), provider, "dest-token")

    provider.end_transfer_leg.assert_not_awaited()
    result = await manager.get_transfer_result("t-123")
    assert result.reason == "no-answer"


def test_cleanup_dispositions_are_system_codes():
    # They must be system codes so the post-call classifier does not treat them
    # as business outcomes (and the filter dropdown knows them).
    assert CALLER_ABANDONED_DURING_TRANSFER in SYSTEM_DISPOSITION_CODES
    assert TRANSFER_DESTINATION_DROPPED in SYSTEM_DISPOSITION_CODES
