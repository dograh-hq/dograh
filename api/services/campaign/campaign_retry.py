"""Resolve retry eligibility before a campaign call becomes terminal."""

from datetime import UTC, datetime, timedelta

from loguru import logger

from api.db import db_client
from api.db.campaign_client import CampaignRetryPlan
from api.db.models import WorkflowRunModel


async def plan_campaign_retry(
    workflow_run: WorkflowRunModel, reason: str, *, organization_id: int
) -> CampaignRetryPlan | None:
    """Read eligibility without publishing a retry or changing campaign counters."""
    if not workflow_run.campaign_id:
        return
    # Legacy campaign runs may have no queue link and cannot be retried.
    if workflow_run.queued_run_id is None:
        return
    campaign = await db_client.get_campaign(
        workflow_run.campaign_id, organization_id=organization_id
    )
    if campaign is None or campaign.state not in ("running", "syncing", "paused"):
        return
    config = campaign.retry_config or {}
    if not config.get("enabled", True) or not config.get(f"retry_on_{reason}", True):
        return
    queued_run = await db_client.get_queued_run_by_id(workflow_run.queued_run_id)
    if queued_run is None or queued_run.campaign_id != campaign.id:
        raise ValueError(f"Campaign run {workflow_run.id} has no matching queue row")

    scheduled_for = None
    if queued_run.retry_count < config.get("max_retries", 1):
        scheduled_for = datetime.now(UTC) + timedelta(
            seconds=config.get("retry_delay_seconds", 120)
        )
    return CampaignRetryPlan(
        campaign.id, workflow_run.queued_run_id, reason, scheduled_for
    )


async def schedule_campaign_retry(
    workflow_run: WorkflowRunModel, reason: str, *, organization_id: int
) -> None:
    plan = await plan_campaign_retry(
        workflow_run, reason, organization_id=organization_id
    )
    if plan is None:
        return
    retry_id = await db_client.record_campaign_retry_decision(
        workflow_run_id=workflow_run.id,
        campaign_id=plan.campaign_id,
        organization_id=organization_id,
        reason=plan.reason,
        scheduled_for=plan.scheduled_for,
    )
    logger.info(
        f"campaign_id: {plan.campaign_id} - Retry decision recorded for run "
        f"{workflow_run.id}: reason={reason}, retry_run_id={retry_id}"
    )


async def schedule_voicemail_retry(workflow_run_id: int | None) -> None:
    """Retry a campaign call that reached a mailbox and left no message."""
    if workflow_run_id is None:
        return
    run = await db_client.get_workflow_run_by_id(workflow_run_id)
    if run is None or not run.campaign_id or run.queued_run_id is None:
        return
    organization_id = run.workflow.organization_id
    if organization_id is None:
        # Older workflows may predate organization scoping.
        campaign = await db_client.get_campaign_by_id(run.campaign_id)
        if campaign is None or campaign.workflow_id != run.workflow_id:
            return
        organization_id = campaign.organization_id
    await schedule_campaign_retry(run, "voicemail", organization_id=organization_id)
