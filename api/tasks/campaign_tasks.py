import asyncio
from typing import Dict, Optional

from loguru import logger

from api.db import db_client
from api.db.campaign_client import BATCH_FAILURE_COUNT_KEY
from api.services.campaign.campaign_call_dispatcher import campaign_call_dispatcher
from api.services.campaign.campaign_event_publisher import (
    get_campaign_event_publisher,
)
from api.services.campaign.source_sync_factory import get_sync_service


async def sync_campaign_source(ctx: Dict, campaign_id: int) -> None:
    """
    Phase 1: Syncs data from configured source to queued_runs table
    - Campaign state should already be 'syncing'
    - Determines source type from campaign configuration
    - Fetches data via the appropriate sync service
    - Creates queued_run entries with unique source_uuid
    - Updates campaign total_rows
    - Records successful sync and starts dispatch only if the campaign is running
    """
    logger.info(f"Starting source sync for campaign {campaign_id}")

    try:
        # Get campaign
        campaign = await db_client.get_campaign_by_id(campaign_id)
        if not campaign:
            raise ValueError(f"Campaign {campaign_id} not found")

        # Get appropriate sync service
        sync_service = get_sync_service(campaign.source_type)

        # Sync source data
        rows_synced = await sync_service.sync_source_data(campaign_id)

        campaign_state = await db_client.finish_campaign_source_sync(
            campaign_id, campaign.organization_id, rows_synced
        )
        if campaign_state != "running":
            logger.info(
                f"Campaign {campaign_id} source sync completed with "
                f"{rows_synced} rows and state {campaign_state}"
            )
            return

        # Publish sync completed event - orchestrator will schedule first batch
        publisher = await get_campaign_event_publisher()
        await publisher.publish_sync_completed(
            campaign_id=campaign_id,
            total_rows=rows_synced,
            source_type=campaign.source_type,
            source_id=campaign.source_id,
        )

        logger.info(
            f"Campaign {campaign_id} source sync completed, {rows_synced} rows synced"
        )

    except Exception as e:
        logger.error(f"Error syncing campaign {campaign_id} source: {e}")

        # Update campaign with error
        await db_client.update_campaign(
            campaign_id=campaign_id,
            state="failed",
            source_sync_status="failed",
            source_sync_error=str(e),
        )
        await db_client.append_campaign_log(
            campaign_id=campaign_id,
            level="error",
            event="source_sync_failed",
            message=f"Source sync failed: {e}",
            details={"error": str(e)},
        )
        raise


async def _report_interrupted_batch(
    campaign_id: int, batch_size: int, failed_count: int
) -> None:
    try:
        publisher = await get_campaign_event_publisher()
        await publisher.publish_batch_completed(
            campaign_id=campaign_id,
            processed_count=0,
            failed_count=failed_count,
            batch_size=batch_size,
            metadata={"interrupted": True},
        )
    except Exception as publish_error:
        logger.error(
            f"Campaign {campaign_id}: could not report the cancelled batch: "
            f"{publish_error}"
        )


async def _fail_campaign(campaign_id: int, error: Exception) -> None:
    """Stop a campaign whose batch hit an error that waiting cannot heal."""
    try:
        await db_client.update_campaign(campaign_id=campaign_id, state="failed")
        await db_client.append_campaign_log(
            campaign_id=campaign_id,
            level="error",
            event="batch_failed",
            message=f"Batch processing failed: {error}",
            details={"error": str(error)},
        )
    except Exception as e:
        logger.error(f"Could not mark campaign {campaign_id} as failed: {e}")


async def _report_failed_batch(
    campaign_id: int, error: Exception, batch_id: Optional[str]
) -> None:
    """Tell the orchestrator, which retries the batch or pauses the campaign.

    If the event cannot be sent, the orchestrator's stale check resumes the campaign.
    """
    try:
        publisher = await get_campaign_event_publisher()
        await publisher.publish_batch_failed(
            campaign_id=campaign_id,
            error=str(error),
            processed_count=0,
            metadata={"batch_id": batch_id},
        )
    except Exception as e:
        logger.error(f"Could not report failed batch of campaign {campaign_id}: {e}")


async def _reset_batch_failures(campaign_id: int) -> None:
    """Forget earlier failed batches, even if the completion event gets lost."""
    try:
        await db_client.reset_campaign_metadata_counter(
            campaign_id, BATCH_FAILURE_COUNT_KEY
        )
    except Exception as e:
        logger.error(f"Could not reset batch failures of campaign {campaign_id}: {e}")


async def process_campaign_batch(
    ctx: Dict, campaign_id: int, batch_size: int = 20
) -> None:
    """
    Phase 2: Processes a batch of queued runs
    - Fetches next batch of 'queued' runs (including due retries)
    - Creates workflow runs with context variables
    - Initiates Twilio calls with rate limiting
    - Updates queued_run state to 'processed'
    - Updates campaign.processed_rows counter
    - Publishes batch_completed event for orchestrator
    - On an error that may pass, publishes batch_failed and leaves the campaign
      running; the orchestrator retries, and pauses it after repeated failures
    """
    logger.info(f"Processing batch for campaign {campaign_id}, batch_size={batch_size}")

    failed_count = 0
    batch_finished = False
    try:
        try:
            result = await campaign_call_dispatcher.process_batch_result(
                campaign_id=campaign_id, batch_size=batch_size
            )
            batch_finished = True
            if result.processed:
                await _reset_batch_failures(campaign_id)
            publisher = await get_campaign_event_publisher()
        except asyncio.CancelledError:
            # The job was cancelled (deadline or worker shutdown) before it
            # could report the batch. Still report it so the orchestrator
            # schedules the next one now instead of waiting for its stuck-batch
            # check. Not once the publish below has started: that event may
            # already have reached Redis, and must not be sent twice.
            logger.warning(f"Campaign {campaign_id} batch cancelled before finishing")
            await _report_interrupted_batch(campaign_id, batch_size, failed_count)
            raise

        # Publish batch completed event - orchestrator will handle next batch scheduling
        await publisher.publish_batch_completed(
            campaign_id=campaign_id,
            processed_count=result.processed,
            failed_count=failed_count,
            batch_size=batch_size,
            metadata=(
                {"waiting_for_capacity": True} if result.waiting_for_capacity else None
            ),
        )

        logger.info(
            f"Campaign {campaign_id} batch completed: processed={result.processed}, "
            f"failed={failed_count}, "
            f"waiting_for_capacity={result.waiting_for_capacity}"
        )

    except Exception as e:
        logger.error(f"Error processing batch for campaign {campaign_id}: {e}")

        if batch_finished:
            # Only the completion event was lost. The contacts are handled, so this
            # is no batch failure: the orchestrator's stale check schedules the next.
            raise

        # ValueError means a missing campaign or unusable telephony settings.
        # Waiting does not heal those. Save the state before the event goes out,
        # so that the orchestrator does not retry the batch.
        if isinstance(e, ValueError):
            await _fail_campaign(campaign_id, e)
        await _report_failed_batch(campaign_id, e, (ctx or {}).get("job_id"))

        raise
