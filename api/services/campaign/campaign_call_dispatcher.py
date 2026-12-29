import asyncio
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import aiohttp
from loguru import logger

from api.db import db_client
from api.db.models import QueuedRunModel, WorkflowRunModel
from api.enums import WorkflowRunState
from api.services.call_concurrency import (
    CallConcurrencyLimitError,
    CallConcurrencySlot,
    call_concurrency,
)
from api.services.call_concurrency.rate_limiter import rate_limiter
from api.services.campaign.circuit_breaker import circuit_breaker
from api.services.campaign.errors import (
    CampaignAdmissionDeferred,
    CampaignDispatchPaused,
    CampaignRateLimitTimeout,
    ConcurrentSlotAcquisitionError,
)
from api.services.campaign.traffic_split import campaign_split, pick_variant
from api.services.enterprise import OutboundPolicyError
from api.services.quota_service import authorize_workflow_run_start
from api.services.telephony.outbound_call import OutboundAttempt, check_outbound_policy
from api.services.workflow.initial_context import merge_external_initial_context
from api.services.workflow.run_creation import prepare_workflow_run_inputs
from api.services.workflow_run_failure import (
    build_run_failure_event,
    mark_workflow_run_failed,
)
from api.utils.common import get_backend_endpoints

if TYPE_CHECKING:
    # Type-only — importing api.services.telephony eagerly triggers the
    # provider package init, which can pull in this module via the routes
    # chain and create a circular import. Runtime calls below lazy-import the
    # factory helpers inside methods instead.
    from api.services.telephony.base import TelephonyProvider


@dataclass(frozen=True)
class BatchResult:
    processed: int
    # No call slot was free, so nothing was claimed. The next batch should
    # wait for capacity (a call ending) instead of being scheduled at once.
    waiting_for_capacity: bool = False


class CampaignCallDispatcher:
    """Manages rate-limited and concurrent-limited call dispatching"""

    async def get_provider_for_campaign(self, campaign) -> "TelephonyProvider":
        """Resolve and pre-flight the provider used by a campaign.

        Legacy campaigns without a pinned configuration select the first active
        outbound-ready config, preferring an explicit default. The resolved id
        is pinned on this detached campaign instance for the rest of the batch.
        """
        from api.services.telephony.factory import get_telephony_provider_by_id
        from api.services.telephony.outbound_readiness import (
            resolve_outbound_configuration_id,
        )

        requested_id = campaign.telephony_configuration_id
        resolved_id = await resolve_outbound_configuration_id(
            requested_id,
            campaign.organization_id,
            db=db_client,
        )
        if requested_id is None:
            logger.warning(
                f"Campaign {campaign.id} has no telephony_configuration_id; "
                f"using ready config {resolved_id} for org "
                f"{campaign.organization_id}"
            )
            campaign.telephony_configuration_id = resolved_id
        return await get_telephony_provider_by_id(resolved_id, campaign.organization_id)

    async def get_org_concurrent_limit(self, organization_id: int) -> int:
        """Get the concurrent call limit for an organization."""
        return await call_concurrency.get_org_concurrent_limit(organization_id)

    # ARQ cancels a batch job at BATCH_JOB_TIMEOUT. Setup, draining cancelled
    # setups and returning claims each have their own bound, and together
    # they finish inside it, so a batch always reports completion.
    BATCH_JOB_TIMEOUT = 300
    BATCH_TIMEOUT = 240
    DRAIN_TIMEOUT = 20
    CLAIM_RETURN_TIMEOUT = 20
    SETUP_CONCURRENCY = 10
    CAPACITY_WAIT_TIMEOUT = 30

    @staticmethod
    def _campaign_max_concurrency(campaign) -> int | None:
        if not campaign.orchestrator_metadata:
            return None
        return campaign.orchestrator_metadata.get("max_concurrency")

    async def _free_slots(self, campaign) -> int | None:
        """Call slots this campaign could use now, or None when unknown."""
        max_concurrency = self._campaign_max_concurrency(campaign)
        try:
            return await call_concurrency.available_slots(
                campaign.organization_id,
                scope_key=(
                    f"campaign:{campaign.id}" if max_concurrency is not None else None
                ),
                scope_max_concurrent=max_concurrency,
            )
        except Exception as e:
            # Slot acquisition still enforces the limits; size the batch as if
            # capacity were unknown.
            logger.warning(
                f"Campaign {campaign.id}: could not read free call slots ({e}); "
                "claiming a full batch"
            )
            return None

    async def process_batch(self, campaign_id: int, batch_size: int = 20) -> int:
        """Claim disjoint rows and set up calls with bounded parallelism.

        Returns the number of calls dispatched.
        """
        return (await self.process_batch_result(campaign_id, batch_size)).processed

    async def process_batch_result(
        self, campaign_id: int, batch_size: int = 20
    ) -> BatchResult:
        """Like :meth:`process_batch`, also saying whether it waited for capacity."""
        campaign = await db_client.get_campaign_by_id(campaign_id)
        if not campaign:
            raise ValueError(f"Campaign {campaign_id} not found")
        if campaign.state != "running":
            return BatchResult(processed=0)

        # Resolve legacy configurations once, and reject incomplete shared setup
        # before taking any claims or concurrency slots.
        await self.get_provider_for_campaign(campaign)

        # Claim only what can dial now. A campaign capped below the batch size
        # would otherwise claim rows that wait for a slot, give up and go back
        # to the queue on every batch.
        claim_limit = batch_size
        free_slots = await self._free_slots(campaign)
        if free_slots is not None:
            if free_slots <= 0:
                logger.info(
                    f"Campaign {campaign_id}: no free call slots; waiting for "
                    "capacity before claiming"
                )
                return BatchResult(processed=0, waiting_for_capacity=True)
            claim_limit = min(batch_size, free_slots)

        queued_runs = await db_client.claim_queued_runs_for_processing(
            campaign_id=campaign_id,
            scheduled_before=datetime.now(UTC),
            limit=claim_limit,
        )
        if not queued_runs:
            return BatchResult(processed=0)

        processed_run_ids: set[int] = set()
        semaphore = asyncio.Semaphore(self.SETUP_CONCURRENCY)

        async def process_one(queued_run):
            async with semaphore:
                try:
                    slot = await self.acquire_concurrent_slot(
                        campaign.organization_id,
                        campaign,
                        timeout=self.CAPACITY_WAIT_TIMEOUT,
                    )
                    run = await self.dispatch_call(queued_run, campaign, slot)
                    # A provider accepted the call. Finish bookkeeping even if the
                    # batch is cancelled; it must never be returned for another dial.
                    await self._await_cleanup(
                        db_client.mark_campaign_run_dispatched(
                            queued_run.id,
                            run.id,
                            campaign.id,
                            campaign.organization_id,
                        )
                    )
                    processed_run_ids.add(queued_run.id)
                except (
                    ConcurrentSlotAcquisitionError,
                    CampaignRateLimitTimeout,
                    CampaignDispatchPaused,
                ):
                    # Admission deferral must not consume a contact attempt.
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        f"Error processing queued run {queued_run.id}: {exc}"
                    )
                    await db_client.update_queued_run(
                        queued_run_id=queued_run.id,
                        state="failed",
                        processed_at=datetime.now(UTC),
                    )

        tasks = {asyncio.create_task(process_one(row)): row for row in queued_runs}
        try:
            # asyncio.wait returns at the deadline; a gather cancelled by a
            # timeout would instead wait for every setup to finish cancelling.
            done, pending = await asyncio.wait(tasks, timeout=self.BATCH_TIMEOUT)
            if pending:
                logger.info(
                    f"Campaign {campaign_id} batch deadline reached; deferring "
                    "remaining work"
                )
            # process_one handles per-contact failures itself; anything that
            # escapes it (e.g. failing to mark a contact failed) fails the
            # batch, as it did before the deadline handling changed.
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    raise task.exception()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            still_running = await self._drain_setups(campaign_id, tasks)
            # A setup can only dial its own contact, so return the claims of
            # setups that have stopped and keep those that might still dial.
            await self._return_unprocessed_claims(
                [row for task, row in tasks.items() if task not in still_running],
                processed_run_ids,
                reason="batch_finished",
            )
        return BatchResult(processed=len(processed_run_ids))

    async def _drain_setups(
        self, campaign_id: int, tasks: Iterable[asyncio.Task]
    ) -> set[asyncio.Task]:
        """Wait for cancelled setups to stop; return those still running.

        A setup still running past the bound may yet reach the provider, so its
        claim must not be returned; stale-claim recovery settles it later.
        """
        _, pending = await asyncio.wait(tasks, timeout=self.DRAIN_TIMEOUT)
        if pending:
            logger.warning(
                f"Campaign {campaign_id}: {len(pending)} call setups still running "
                f"{self.DRAIN_TIMEOUT}s after the batch deadline; leaving their "
                "claims to stale-claim recovery"
            )
        return pending

    @staticmethod
    async def _await_cleanup(operation):
        """Finish a short persistence/release operation before propagating cancellation."""
        task = asyncio.create_task(operation)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _return_unprocessed_claims(
        self,
        queued_runs: list[QueuedRunModel],
        processed_run_ids: set[int],
        *,
        reason: str,
    ) -> None:
        queued_run_ids = [
            queued_run.id
            for queued_run in queued_runs
            if queued_run.id not in processed_run_ids
        ]
        if not queued_run_ids:
            return

        try:
            # Bounded so a slow database cannot push the batch past its job
            # deadline; unreturned claims are recovered as stale later.
            async with asyncio.timeout(self.CLAIM_RETURN_TIMEOUT):
                returned_count = (
                    await db_client.return_processing_queued_runs_without_workflow(
                        queued_run_ids
                    )
                )
            logger.info(
                f"Returned {returned_count}/{len(queued_run_ids)} claimed queued runs "
                f"back to queued state; reason={reason}; "
                f"queued_run_ids={queued_run_ids}"
            )
        except Exception as revert_error:
            logger.error(
                f"Failed to return claimed queued runs; reason={reason}; "
                f"queued_run_ids={queued_run_ids}; error={revert_error!r}"
            )

    async def dispatch_call(
        self,
        queued_run: QueuedRunModel,
        campaign,
        concurrency_slot: CallConcurrencySlot,
    ) -> WorkflowRunModel:
        """Own the acquired slot until a provider accepts (or may have accepted) a call."""
        workflow_run = None
        attempted = False
        accepted = False
        initiation_error = None
        try:
            # Avoid creating workflow history for contacts already paused while
            # they waited for capacity or a batch setup slot.
            await self._ensure_campaign_running(campaign.id, campaign.organization_id)
            phone_number = queued_run.context_variables.get("phone_number")
            if not phone_number:
                raise ValueError(f"No phone number in queued run {queued_run.id}")
            split = campaign_split(campaign)
            variant = pick_variant(split, phone_number)
            workflow_id = variant["workflow_id"]
            workflow = await db_client.get_workflow(
                workflow_id,
                organization_id=campaign.organization_id,
            )
            if not workflow:
                raise ValueError(f"Workflow {workflow_id} not found")

            provider = await self.get_provider_for_campaign(campaign)
            from_number = await rate_limiter.select_from_number(
                campaign.organization_id,
                campaign.telephony_configuration_id,
                provider.from_numbers,
            )
            initial_context = {
                **merge_external_initial_context({}, queued_run.context_variables),
                "campaign_id": campaign.id,
                "provider": provider.PROVIDER_NAME,
                "source_uuid": queued_run.source_uuid,
                "caller_number": from_number,
                "called_number": phone_number,
                "direction": "outbound",
                "telephony_configuration_id": campaign.telephony_configuration_id,
            }
            run_inputs = await prepare_workflow_run_inputs(
                db_client, workflow, definition_id=variant["workflow_definition_id"]
            )
            attempt = OutboundAttempt()
            workflow_run = await db_client.create_workflow_run(
                outbound_attempt_digest=attempt.digest,
                name=f"WR-CAMPAIGN-{campaign.id}-{queued_run.id}",
                workflow_id=workflow_id,
                mode=provider.PROVIDER_NAME,
                contact_phone=phone_number,
                user_id=campaign.created_by,
                initial_context=initial_context,
                campaign_id=campaign.id,
                queued_run_id=queued_run.id,
                organization_id=campaign.organization_id,
                definition_id=run_inputs.definition_id,
                campaign_traffic_split={
                    "variant_id": variant["id"],
                    "revision": split["revision"],
                    "workflow_definition_id": variant["workflow_definition_id"],
                    "weight": variant["weight"],
                },
            )
            await call_concurrency.bind_workflow_run(concurrency_slot, workflow_run.id)
            if queued_run.context_variables.get("is_retry"):
                reason = queued_run.context_variables.get("retry_reason", "unknown")
                await db_client.update_workflow_run(
                    run_id=workflow_run.id,
                    gathered_context={"call_tags": ["retry", f"retry_reason_{reason}"]},
                )
            quota = await authorize_workflow_run_start(
                workflow_id=workflow_id,
                organization_id=campaign.organization_id,
                workflow_run_id=workflow_run.id,
            )
            if not quota.has_quota:
                if quota.status_code in (429, 503):
                    raise CampaignAdmissionDeferred(
                        quota.error_message, quota.retry_after or 30
                    )
                if quota.status_code == 403 and quota.error_code == "admission_denied":
                    try:
                        await db_client.pause_running_campaign(
                            campaign.id, campaign.organization_id
                        )
                    except Exception as exc:
                        logger.exception(
                            "Could not pause campaign {} after denial", campaign.id
                        )
                        # The pause did not persist. Back off before retrying the
                        # denial instead of immediately reclaiming the contact.
                        raise CampaignAdmissionDeferred(
                            "Campaign pause unavailable", 60
                        ) from exc
                    raise CampaignDispatchPaused(quota.error_message)
                raise ValueError(quota.error_message or "Quota exceeded")

            backend_endpoint, _ = await get_backend_endpoints()
            webhook_url = (
                f"{backend_endpoint}/api/v1/telephony/{provider.WEBHOOK_ENDPOINT}"
                f"?workflow_id={workflow_id}"
                f"&workflow_run_id={workflow_run.id}"
                f"&organization_id={campaign.organization_id}"
            )
            await self.apply_rate_limit(
                campaign.organization_id,
                campaign.rate_limit_per_second,
                scope_key=f"campaign:{campaign.id}",
                campaign_id=campaign.id,
                phone_number=phone_number,
            )
            # No DB read or other wait after the final rate admission.
            attempted = True
            try:
                call_result = await attempt.place(
                    provider,
                    to_number=phone_number,
                    webhook_url=webhook_url,
                    workflow_run_id=workflow_run.id,
                    from_number=from_number,
                    workflow_id=workflow_id,
                    organization_id=campaign.organization_id,
                )
            except Exception as exc:
                initiation_error = exc
                await self._await_cleanup(
                    circuit_breaker.pause_on_provider_error(
                        organization_id=campaign.organization_id,
                        workflow_run_id=workflow_run.id,
                        provider=provider.PROVIDER_NAME,
                        service="telephony",
                        exception=exc,
                    )
                )
                raise
            accepted = True
            await db_client.update_workflow_run(
                run_id=workflow_run.id,
                gathered_context={
                    "provider": provider.PROVIDER_NAME,
                    "call_id": call_result.call_id,
                    **(call_result.provider_metadata or {}),
                },
            )
            return workflow_run
        except (Exception, asyncio.CancelledError) as exc:
            if accepted:
                # Bookkeeping failure cannot free capacity occupied by a real call.
                logger.exception(
                    f"Call accepted for run {workflow_run.id}; persistence interrupted"
                )
                if isinstance(exc, asyncio.CancelledError):
                    await self._await_cleanup(
                        db_client.mark_campaign_run_dispatched(
                            queued_run.id,
                            workflow_run.id,
                            campaign.id,
                            campaign.organization_id,
                        )
                    )
                    raise
                return workflow_run

            # Cancellation while recording a provider rejection must not turn
            # that known rejection into a possibly live call.
            cleanup_error = initiation_error or exc
            uncertain = attempted and isinstance(
                cleanup_error,
                (
                    asyncio.CancelledError,
                    TimeoutError,
                    ConnectionError,
                    aiohttp.ClientError,
                ),
            )
            await self._await_cleanup(
                self._finish_interrupted_dispatch(
                    queued_run,
                    campaign,
                    workflow_run,
                    concurrency_slot,
                    cleanup_error,
                    uncertain=uncertain,
                    attempted=attempted,
                )
            )
            raise

    async def _finish_interrupted_dispatch(
        self,
        queued_run,
        campaign,
        workflow_run,
        slot,
        error,
        *,
        uncertain: bool,
        attempted: bool,
    ) -> None:
        message = str(error) or "Call setup cancelled"
        if uncertain:
            # A request may have reached the provider. Never requeue it or free
            # a possibly live slot: a terminal callback releases it, and failing
            # that it stops counting after the stale-call timeout, when stale
            # recovery also fails the run. Save the run first in case updating
            # the queue fails.
            context = {"error": message, "call_initiation_uncertain": True}
            uncertain_at = datetime.now(UTC)
            await db_client.update_workflow_run(
                run_id=workflow_run.id,
                gathered_context=context,
                logs={
                    "campaign_dispatch": {
                        "outcome": "uncertain",
                        "uncertain_at": uncertain_at.isoformat(),
                    }
                },
            )
            await db_client.update_queued_run(
                queued_run_id=queued_run.id,
                state="failed",
                processed_at=uncertain_at,
            )
            logger.warning(
                f"Uncertain call initiation for run {workflow_run.id}; slot retained"
            )
            return

        try:
            if workflow_run:
                logs = {
                    "campaign_dispatch": {
                        "outcome": "failed" if attempted else "not_started",
                    },
                    "telephony_status_callbacks": [
                        {
                            "status": "failed",
                            "timestamp": datetime.now(UTC).isoformat(),
                            "data": {"error": message},
                        },
                    ],
                }
                if isinstance(error, OutboundPolicyError):
                    # A definitive rejection has no later provider callback.
                    # Commit the dispatch marker with the failure and notification.
                    await mark_workflow_run_failed(
                        workflow_run.id,
                        message,
                        organization_id=campaign.organization_id,
                        error_disposition=error.disposition,
                        extra_logs=logs,
                    )
                else:
                    await db_client.update_workflow_run(
                        run_id=workflow_run.id,
                        is_completed=True,
                        state=WorkflowRunState.COMPLETED.value,
                        gathered_context={"error": message},
                        logs=logs,
                    )
            if attempted:
                # Persist a known rejection even if cancellation prevents the
                # batch's ordinary exception handler from doing so.
                await db_client.update_queued_run(
                    queued_run_id=queued_run.id,
                    state="failed",
                    processed_at=datetime.now(UTC),
                )
            elif isinstance(
                error,
                (
                    asyncio.CancelledError,
                    CampaignRateLimitTimeout,
                    CampaignDispatchPaused,
                ),
            ):
                schedule = {}
                if isinstance(error, CampaignAdmissionDeferred):
                    schedule["scheduled_for"] = datetime.now(UTC) + timedelta(
                        seconds=error.retry_after
                    )
                await db_client.update_queued_run(
                    queued_run_id=queued_run.id,
                    state="queued",
                    **schedule,
                )
        finally:
            # Also release the raw slot if cancellation interrupted mapping it.
            try:
                if workflow_run:
                    await call_concurrency.release_workflow_run_slot(workflow_run.id)
            finally:
                await call_concurrency.release_slot(slot)

    async def recover_stale_dispatches(self) -> None:
        """Fail campaign calls the provider never reported on."""
        timeout = rate_limiter.stale_call_timeout
        message = (
            f"The telephony provider reported no status for this call within "
            f"{timeout // 60} minutes, so it was marked as failed."
        )
        run_ids = await db_client.recover_stale_campaign_dispatches(
            stale_before=datetime.now(UTC) - timedelta(seconds=timeout),
            error_message=message,
            failure_event=build_run_failure_event(message),
        )
        if run_ids:
            logger.warning(
                f"Marked {len(run_ids)} campaign calls failed after "
                f"{timeout // 60} minutes without provider status: runs {run_ids}"
            )

    @staticmethod
    async def _ensure_campaign_running(campaign_id: int, organization_id: int) -> None:
        try:
            current = await db_client.get_campaign(campaign_id, organization_id)
        except Exception as exc:
            logger.error(
                "Cannot verify campaign {} state for org {} before dialing ({})",
                campaign_id,
                organization_id,
                type(exc).__name__,
            )
            raise CampaignDispatchPaused(
                "Cannot verify campaign state before dialing"
            ) from exc
        if current is None or current.state != "running":
            raise CampaignDispatchPaused("Campaign is no longer running")

    async def apply_rate_limit(
        self,
        organization_id: int,
        rate_limit: int,
        *,
        scope_key: str,
        campaign_id: int,
        phone_number: str,
    ) -> None:
        """Wait on the same campaign bucket used to admit actual dial attempts."""
        deadline = time.monotonic() + self.CAPACITY_WAIT_TIMEOUT
        while True:
            # Refresh after each wait, then take a token immediately before
            # dialing. Slow DB reads cannot spend admission in an earlier window.
            await self._ensure_campaign_running(campaign_id, organization_id)
            try:
                await check_outbound_policy(organization_id, phone_number)
            except OutboundPolicyError as exc:
                if exc.status_code == 503:
                    # The policy has not made a decision. Keep the row for a
                    # later attempt without spending a dial token.
                    raise CampaignAdmissionDeferred(str(exc), retry_after=60) from exc
                raise
            if await rate_limiter.acquire_token(
                organization_id,
                rate_limit,
                scope_key=scope_key,
            ):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CampaignRateLimitTimeout(
                    "Campaign dial rate unavailable; retry later"
                )
            wait_time = await rate_limiter.get_next_available_slot(
                organization_id,
                rate_limit,
                scope_key=scope_key,
            )
            await asyncio.sleep(min(remaining, max(0.01, wait_time)))

    async def acquire_concurrent_slot(
        self, organization_id: int, campaign: any, timeout: float = 30
    ) -> CallConcurrencySlot:
        """
        Acquires a concurrent call slot - waits if necessary until a slot is available.

        Args:
            organization_id: The organization ID
            campaign: The campaign object
            timeout: Maximum time to wait for a slot (default 30 seconds)

        Returns the slot which must be released when the call completes.

        Raises:
            ConcurrentSlotAcquisitionError: If slot cannot be acquired within timeout
        """
        # Check for campaign-level max_concurrency in orchestrator_metadata.
        # It caps this campaign's own concurrent calls via a campaign-scoped
        # counter — the org-wide limit still applies on top, but calls from
        # other sources (WebRTC, inbound, other campaigns) don't count
        # against the campaign's cap.
        campaign_max_concurrency = self._campaign_max_concurrency(campaign)

        try:
            return await call_concurrency.acquire_org_slot(
                organization_id,
                source=f"campaign:{campaign.id}",
                timeout=timeout,
                scope_key=(
                    f"campaign:{campaign.id}"
                    if campaign_max_concurrency is not None
                    else None
                ),
                scope_max_concurrent=campaign_max_concurrency,
                retry_interval=1,
            )
        except CallConcurrencyLimitError as e:
            raise ConcurrentSlotAcquisitionError(
                organization_id=organization_id,
                campaign_id=campaign.id,
                wait_time=e.wait_time,
            ) from e

    async def release_call_slot(self, workflow_run_id: int) -> bool:
        """Provider status callbacks release the real org/campaign reservation."""
        return await call_concurrency.release_workflow_run_slot(workflow_run_id)


# Global instance
campaign_call_dispatcher = CampaignCallDispatcher()
