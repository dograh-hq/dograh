from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import String, and_, case, cast, func, or_, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import joinedload

from api.db.base_client import BaseDBClient, json_serializer
from api.db.filters import apply_workflow_run_filters, get_workflow_run_order_clause
from api.db.models import (
    INITIALIZED_CAMPAIGN_RUNS,
    CampaignModel,
    OrganizationModel,
    QueuedRunModel,
    WorkflowDefinitionModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.enums import WorkflowRunState
from api.schemas.campaign import TrafficSplitRequest
from api.schemas.workflow import WorkflowRunResponseSchema
from api.services.workflow.run_usage_response import format_public_cost_info
from api.utils.recording_artifacts import get_recording_storage_key

# orchestrator_metadata key: failed batches in a row
BATCH_FAILURE_COUNT_KEY = "consecutive_batch_failures"


@dataclass(frozen=True)
class CampaignRetryPlan:
    campaign_id: int
    queued_run_id: int
    reason: str
    scheduled_for: datetime | None


class CampaignClient(BaseDBClient):
    @staticmethod
    def _possibly_dispatched_workflow_exists():
        return (
            select(WorkflowRunModel.id)
            .where(
                WorkflowRunModel.queued_run_id == QueuedRunModel.id,
                func.coalesce(
                    WorkflowRunModel.logs["campaign_dispatch"]["outcome"].as_string(),
                    "unknown",
                )
                != "not_started",
            )
            .exists()
        )

    async def recover_stale_campaign_claims(
        self, campaign_id: int, organization_id: int, *, claimed_before: datetime
    ) -> int:
        """Recover expired claims without redialing possibly accepted calls.

        Claim age is independent of campaign activity and orchestrator memory.
        Missing timestamps (pre-migration claims) get a full lease first. Workflow
        history is only safe to requeue when every setup explicitly never dialed.
        Otherwise settle dispatch bookkeeping; active calls still block completion.
        """
        now = datetime.now(UTC)
        owned_campaign = select(CampaignModel.id).where(
            CampaignModel.id == campaign_id,
            CampaignModel.organization_id == organization_id,
            CampaignModel.state == "running",
        )
        processing = (
            QueuedRunModel.campaign_id.in_(owned_campaign),
            QueuedRunModel.state == "processing",
        )
        workflow_exists = self._possibly_dispatched_workflow_exists()
        async with self.async_session() as session:
            await session.execute(
                update(QueuedRunModel)
                .where(*processing, QueuedRunModel.claimed_at.is_(None))
                .values(claimed_at=now)
                .execution_options(synchronize_session=False)
            )
            result = await session.execute(
                update(QueuedRunModel)
                .where(*processing, QueuedRunModel.claimed_at <= claimed_before)
                .values(
                    state=case((workflow_exists, "processed"), else_="queued").cast(
                        QueuedRunModel.state.type
                    ),
                    processed_at=case((workflow_exists, now), else_=None),
                    claimed_at=None,
                )
                .returning(QueuedRunModel.state)
                .execution_options(synchronize_session=False)
            )
            states = result.scalars().all()
            processed_count = states.count("processed")
            if processed_count:
                await session.execute(
                    update(CampaignModel)
                    .where(
                        CampaignModel.id == campaign_id,
                        CampaignModel.organization_id == organization_id,
                    )
                    .values(
                        processed_rows=CampaignModel.processed_rows + processed_count,
                        updated_at=now,
                    )
                )
            await session.commit()
            return len(states)

    async def recover_stale_campaign_dispatches(
        self,
        *,
        stale_before: datetime,
        error_message: str,
        failure_event: dict[str, Any],
        limit: int = 100,
    ) -> list[int]:
        """Fail campaign calls the provider never reported on, under a run lock.

        A campaign run still ``initialized`` with no provider callback this long
        after it was created will never start: the request to the provider was
        lost, or the provider accepted it and went silent. Nothing else ends
        such a run, and an unfinished run keeps its campaign from completing.
        Its capacity slot needs no cleanup here: slots stop counting after the
        same timeout (``RateLimiter.stale_call_timeout``).

        Worker-only cross-campaign scan. Filtering on the literal predicate of
        ``idx_workflow_runs_campaign_initialized`` keeps it on that index: a few
        live rows instead of every campaign run ever made. At most ``limit``
        runs are failed per call, and only those are locked.
        """
        stale = (
            text(INITIALIZED_CAMPAIGN_RUNS),
            WorkflowRunModel.is_completed.is_not(True),
            WorkflowRunModel.created_at <= stale_before,
        )

        def unreported(logs: dict | None) -> bool:
            # Checked here, not in SQL: Postgres fails a JSON operator on a row
            # whose logs hold a NUL, and one such row would stop this scan for
            # every campaign.
            return not (logs or {}).get("telephony_status_callbacks")

        async with self.async_session() as session:
            # Pick without locking, a page at a time. A call the provider did
            # report on can stay initialized for good, and must not hold up
            # the stale calls behind it.
            picked: list[int] = []
            after_id = 0
            while len(picked) < limit:
                page = (
                    await session.execute(
                        select(WorkflowRunModel.id, WorkflowRunModel.logs)
                        .where(*stale, WorkflowRunModel.id > after_id)
                        .order_by(WorkflowRunModel.id)
                        .limit(limit)
                    )
                ).all()
                picked += [run_id for run_id, logs in page if unreported(logs)]
                if len(page) < limit:
                    break
                after_id = page[-1].id
            if not picked:
                return []
            # Lock only what will change, and look again under the lock: a
            # callback may have landed since the read.
            locked = (
                await session.scalars(
                    select(WorkflowRunModel)
                    .where(*stale, WorkflowRunModel.id.in_(picked[:limit]))
                    .order_by(WorkflowRunModel.id)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            runs = [run for run in locked if unreported(run.logs)]
            now = datetime.now(UTC)
            for run in runs:
                context = run.gathered_context or {}
                logs = run.logs or {}
                run.state = WorkflowRunState.COMPLETED.value
                run.is_completed = True
                run.gathered_context = {
                    **context,
                    # An uncertain dispatch already recorded why it was unsure.
                    "error": context.get("error") or error_message,
                    "call_status": "failed",
                    "call_disposition": "failed",
                }
                run.logs = {
                    **logs,
                    "campaign_dispatch": {
                        **(logs.get("campaign_dispatch") or {}),
                        "outcome": "stale",
                        "recovered_at": now.isoformat(),
                        "reason": (
                            "call_initiation_uncertainty_expired"
                            if context.get("call_initiation_uncertain")
                            else "no_provider_status"
                        ),
                    },
                    # Shown in the run transcript, like any call that failed
                    # before its pipeline started.
                    "realtime_feedback_events": [
                        *(logs.get("realtime_feedback_events") or []),
                        failure_event,
                    ],
                }
                # Also finish a claim if dispatch cleanup stopped between
                # saving uncertainty and marking the queue row failed.
                await session.execute(
                    update(QueuedRunModel)
                    .where(
                        QueuedRunModel.id == run.queued_run_id,
                        QueuedRunModel.campaign_id == run.campaign_id,
                        QueuedRunModel.state.in_(["queued", "processing"]),
                    )
                    .values(state="failed", processed_at=now)
                )
            # Read before the commit, which expires the loaded runs.
            run_ids = [run.id for run in runs]
            await session.commit()
            return run_ids

    async def has_dispatchable_campaign_runs(
        self, campaign_id: int, organization_id: int
    ) -> bool:
        """Whether queued work is ready now; future retries are not dispatchable."""
        async with self.async_session() as session:
            return bool(
                await session.scalar(
                    select(
                        select(QueuedRunModel.id)
                        .join(
                            CampaignModel,
                            CampaignModel.id == QueuedRunModel.campaign_id,
                        )
                        .where(
                            CampaignModel.id == campaign_id,
                            CampaignModel.organization_id == organization_id,
                            QueuedRunModel.state == "queued",
                            or_(
                                QueuedRunModel.scheduled_for.is_(None),
                                QueuedRunModel.scheduled_for <= datetime.now(UTC),
                            ),
                        )
                        .exists()
                    )
                )
            )

    async def complete_campaign_if_idle(
        self, campaign_id: int, organization_id: int
    ) -> Optional[CampaignModel]:
        """Complete once, only after source sync, dispatch and calls have settled.

        Future retries remain queued and block completion. Retry decisions must
        be persisted before the original workflow run becomes terminal.
        """
        pending_rows = (
            select(QueuedRunModel.id)
            .where(
                QueuedRunModel.campaign_id == CampaignModel.id,
                QueuedRunModel.state.in_(["queued", "processing"]),
            )
            .exists()
        )
        active_calls = (
            select(WorkflowRunModel.id)
            .where(
                WorkflowRunModel.campaign_id == CampaignModel.id,
                or_(
                    WorkflowRunModel.state != WorkflowRunState.COMPLETED.value,
                    WorkflowRunModel.is_completed.is_not(True),
                ),
            )
            .exists()
        )
        async with self.async_session() as session:
            result = await session.execute(
                update(CampaignModel)
                .where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                    CampaignModel.state == "running",
                    CampaignModel.source_sync_status == "completed",
                    ~pending_rows,
                    ~active_calls,
                )
                .values(state="completed", completed_at=datetime.now(UTC))
                .returning(CampaignModel)
                .execution_options(synchronize_session=False)
            )
            campaign = result.scalar_one_or_none()
            await session.commit()
            if campaign is not None:
                await session.refresh(campaign)
            return campaign

    async def record_campaign_retry_decision(
        self,
        workflow_run_id: int,
        campaign_id: int,
        organization_id: int,
        reason: str,
        scheduled_for: Optional[datetime],
        *,
        transaction: AsyncSession | None = None,
    ) -> Optional[int]:
        """Persist a retry (or exhausted attempt) once, before run finalization.

        The decision and new queue row/counter share a transaction. Serializing
        on the run makes duplicate provider callbacks and legacy retry events
        harmless. A missing scheduled_for means the retry limit was reached.
        Recovery passes the session holding the run lock and owns the commit.
        """
        async with (
            nullcontext(transaction)
            if transaction is not None
            else self.async_session()
        ) as session:
            campaign = await session.scalar(
                select(CampaignModel).where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                    CampaignModel.state.in_(["running", "syncing", "paused"]),
                )
            )
            if campaign is None:
                return None
            run = await session.scalar(
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowModel.id == WorkflowRunModel.workflow_id)
                .where(
                    WorkflowRunModel.id == workflow_run_id,
                    WorkflowRunModel.campaign_id == campaign_id,
                    or_(
                        WorkflowModel.organization_id == organization_id,
                        and_(
                            reason == "voicemail",
                            WorkflowModel.organization_id.is_(None),
                            WorkflowModel.id == campaign.workflow_id,
                        ),
                    ),
                )
                .with_for_update(of=WorkflowRunModel)
            )
            if run is None:
                return None
            previous = (run.logs or {}).get("campaign_retry_decision")
            if previous is not None:
                return previous.get("retry_run_id")
            original = await session.scalar(
                select(QueuedRunModel).where(
                    QueuedRunModel.id == run.queued_run_id,
                    QueuedRunModel.campaign_id == campaign_id,
                )
            )
            if original is None:
                raise ValueError(
                    f"Campaign run {workflow_run_id} has no matching queue row"
                )

            # Recognize retries created by the earlier event-driven path too.
            retry = await session.scalar(
                select(QueuedRunModel)
                .where(
                    QueuedRunModel.parent_queued_run_id == original.id,
                    QueuedRunModel.campaign_id == campaign_id,
                )
                .limit(1)
            )
            if retry is None and scheduled_for is not None:
                retry = QueuedRunModel(
                    campaign_id=campaign_id,
                    source_uuid=f"{original.source_uuid}_retry_{original.retry_count + 1}",
                    context_variables={
                        **original.context_variables,
                        "is_retry": True,
                        "retry_attempt": original.retry_count + 1,
                        "retry_reason": reason,
                    },
                    state="queued",
                    retry_count=original.retry_count + 1,
                    parent_queued_run_id=original.id,
                    scheduled_for=scheduled_for,
                    retry_reason=reason,
                )
                session.add(retry)
                await session.flush()
            elif retry is None:
                await session.execute(
                    update(CampaignModel)
                    .where(
                        CampaignModel.id == campaign_id,
                        CampaignModel.organization_id == organization_id,
                    )
                    .values(failed_rows=CampaignModel.failed_rows + 1)
                )

            retry_id = retry.id if retry else None
            run.logs = {
                **(run.logs or {}),
                "campaign_retry_decision": {
                    "reason": reason,
                    "retry_run_id": retry_id,
                    "outcome": "scheduled" if retry else "exhausted",
                },
            }
            if transaction is None:
                await session.commit()
            return retry_id

    async def create_campaign(
        self,
        name: str,
        workflow_id: int,
        source_type: str,
        source_id: str,
        user_id: int,
        organization_id: int,
        retry_config: Optional[dict] = None,
        max_concurrency: Optional[int] = None,
        schedule_config: Optional[dict] = None,
        circuit_breaker: Optional[dict] = None,
        telephony_configuration_id: Optional[int] = None,
        rate_limit_per_second: int = 1,
        traffic_split: dict | None = None,
    ) -> CampaignModel:
        """Create a new campaign"""
        async with self.async_session() as session:
            # Build orchestrator_metadata with max_concurrency if provided
            orchestrator_metadata = {}
            if traffic_split is not None:
                orchestrator_metadata["traffic_split"] = traffic_split
            if max_concurrency is not None:
                orchestrator_metadata["max_concurrency"] = max_concurrency
            if schedule_config is not None:
                orchestrator_metadata["schedule_config"] = schedule_config
            if circuit_breaker is not None:
                orchestrator_metadata["circuit_breaker"] = circuit_breaker

            campaign = CampaignModel(
                name=name,
                workflow_id=workflow_id,
                source_type=source_type,
                source_id=source_id,
                created_by=user_id,
                organization_id=organization_id,
                retry_config=(
                    retry_config
                    if retry_config
                    else CampaignModel.retry_config.default.arg
                ),
                orchestrator_metadata=orchestrator_metadata,
                telephony_configuration_id=telephony_configuration_id,
                rate_limit_per_second=rate_limit_per_second,
            )
            session.add(campaign)
            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(campaign)
            return campaign

    async def mark_campaign_run_dispatched(
        self,
        queued_run_id: int,
        workflow_run_id: int,
        campaign_id: int,
        organization_id: int,
    ) -> bool:
        """Record a dispatch and its campaign progress once, in one transaction."""
        async with self.async_session() as session:
            owned_campaign = select(CampaignModel.id).where(
                CampaignModel.id == campaign_id,
                CampaignModel.organization_id == organization_id,
            )
            dispatched_run = (
                select(WorkflowRunModel.id)
                .where(
                    WorkflowRunModel.id == workflow_run_id,
                    WorkflowRunModel.queued_run_id == QueuedRunModel.id,
                    WorkflowRunModel.campaign_id == campaign_id,
                )
                .exists()
            )
            result = await session.execute(
                update(QueuedRunModel)
                .where(
                    QueuedRunModel.id == queued_run_id,
                    QueuedRunModel.campaign_id.in_(owned_campaign),
                    QueuedRunModel.state == "processing",
                    dispatched_run,
                )
                .values(
                    state="processed",
                    processed_at=datetime.now(UTC),
                    claimed_at=None,
                )
            )
            if result.rowcount:
                await session.execute(
                    update(CampaignModel)
                    .where(
                        CampaignModel.id == campaign_id,
                        CampaignModel.organization_id == organization_id,
                    )
                    .values(
                        processed_rows=CampaignModel.processed_rows + 1,
                        updated_at=datetime.now(UTC),
                    )
                )
            await session.commit()
            return bool(result.rowcount)

    async def get_campaigns(
        self,
        organization_id: int,
        *,
        limit: int | None,
        offset: int,
        sort_by: str,
        sort_order: str,
    ) -> tuple[list[CampaignModel], int]:
        columns = {
            "id": CampaignModel.id,
            "created_at": CampaignModel.created_at,
            "name": func.lower(CampaignModel.name),
            "state": cast(CampaignModel.state, String),
        }
        # Keep tied values in a stable order across page boundaries.
        order = [columns[sort_by]]
        if sort_by != "id":
            order.append(CampaignModel.id)
        if sort_order == "desc":
            order = [column.desc() for column in order]

        scope = CampaignModel.organization_id == organization_id
        query = select(CampaignModel).where(scope).order_by(*order)
        async with self.async_session() as session:
            if limit is None:
                campaigns = list((await session.scalars(query)).all())
                return campaigns, len(campaigns)

            total = await session.scalar(
                select(func.count()).select_from(CampaignModel).where(scope)
            )
            campaigns = await session.scalars(query.offset(offset).limit(limit))
            return list(campaigns.all()), total

    async def get_latest_campaign(
        self,
        organization_id: int,
    ) -> Optional[CampaignModel]:
        """Get the most recently created campaign for an organization"""
        async with self.async_session() as session:
            query = (
                select(CampaignModel)
                .where(CampaignModel.organization_id == organization_id)
                .order_by(CampaignModel.created_at.desc())
                .limit(1)
            )
            result = await session.execute(query)
            return result.scalars().first()

    async def get_campaign(
        self,
        campaign_id: int,
        organization_id: int,
    ) -> Optional[CampaignModel]:
        """Get single campaign by ID, ensuring organization access"""
        async with self.async_session() as session:
            query = select(CampaignModel).where(
                CampaignModel.id == campaign_id,
                CampaignModel.organization_id == organization_id,
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def pause_running_campaign(
        self, campaign_id: int, organization_id: int
    ) -> None:
        """A late admission denial must never reopen a terminal campaign."""
        async with self.async_session() as session:
            await session.execute(
                update(CampaignModel)
                .where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                    CampaignModel.state == "running",
                )
                .values(state="paused")
            )
            await session.commit()

    async def update_campaign_state(
        self,
        campaign_id: int,
        state: str,
        organization_id: int,
    ) -> CampaignModel:
        """Update campaign state (start/pause/resume)"""
        async with self.async_session() as session:
            query = select(CampaignModel).where(
                CampaignModel.id == campaign_id,
                CampaignModel.organization_id == organization_id,
            )
            result = await session.execute(query)
            campaign = result.scalar_one_or_none()

            if not campaign:
                raise ValueError(f"Campaign {campaign_id} not found")

            campaign.state = state
            if state == "running" and not campaign.started_at:
                campaign.started_at = datetime.now(UTC)
            elif state in ["completed", "failed"]:
                campaign.completed_at = datetime.now(UTC)

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(campaign)
            return campaign

    async def get_campaign_runs(
        self,
        campaign_id: int,
        organization_id: int,
    ) -> list[WorkflowRunModel]:
        """Get workflow runs for a campaign"""
        async with self.async_session() as session:
            # First verify campaign belongs to organization
            campaign_query = select(CampaignModel).where(
                CampaignModel.id == campaign_id,
                CampaignModel.organization_id == organization_id,
            )
            campaign_result = await session.execute(campaign_query)
            campaign = campaign_result.scalar_one_or_none()

            if not campaign:
                raise ValueError(f"Campaign {campaign_id} not found")

            query = (
                select(WorkflowRunModel)
                .where(WorkflowRunModel.campaign_id == campaign_id)
                .order_by(WorkflowRunModel.created_at.desc())
            )

            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_campaign_runs_paginated(
        self,
        campaign_id: int,
        organization_id: int,
        limit: int = 50,
        offset: int = 0,
        filters: Optional[List[Dict[str, Any]]] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = "desc",
    ) -> tuple[list[WorkflowRunResponseSchema], int]:
        """Get workflow runs for a campaign with pagination, filters and sorting"""
        async with self.async_session() as session:
            # First verify campaign belongs to organization
            campaign_query = select(CampaignModel).where(
                CampaignModel.id == campaign_id,
                CampaignModel.organization_id == organization_id,
            )
            campaign_result = await session.execute(campaign_query)
            campaign = campaign_result.scalar_one_or_none()

            if not campaign:
                raise ValueError(f"Campaign {campaign_id} not found")

            # Build base query
            base_query = select(WorkflowRunModel).where(
                WorkflowRunModel.campaign_id == campaign_id
            )

            # Apply filters
            base_query = apply_workflow_run_filters(base_query, filters)

            # Count total with filters
            count_query = base_query.with_only_columns(func.count(WorkflowRunModel.id))
            count_result = await session.execute(count_query)
            total_count = count_result.scalar()

            # Get paginated results with filters and sorting
            order_clause = get_workflow_run_order_clause(sort_by, sort_order)
            result = await session.execute(
                base_query.options(
                    joinedload(WorkflowRunModel.workflow),
                    joinedload(WorkflowRunModel.definition),
                )
                .order_by(order_clause, WorkflowRunModel.id.desc())
                .limit(limit)
                .offset(offset)
            )

            runs = [
                WorkflowRunResponseSchema.model_validate(
                    {
                        "id": run.id,
                        "workflow_id": run.workflow_id,
                        "workflow_name": run.workflow.name if run.workflow else None,
                        "version_number": run.definition.version_number
                        if run.definition
                        else None,
                        "name": run.name,
                        "mode": run.mode,
                        "created_at": run.created_at,
                        "is_completed": run.is_completed,
                        "recording_url": run.recording_url,
                        "transcript_url": run.transcript_url,
                        "user_recording_url": get_recording_storage_key(
                            run.extra, "user"
                        ),
                        "bot_recording_url": get_recording_storage_key(
                            run.extra, "bot"
                        ),
                        "cost_info": format_public_cost_info(
                            run.cost_info, run.usage_info
                        ),
                        "definition_id": run.definition_id,
                        "initial_context": run.initial_context,
                        "gathered_context": run.gathered_context,
                        "call_type": run.call_type,
                    }
                )
                for run in result.scalars().all()
            ]
            return runs, total_count

    async def create_redial_campaign(
        self,
        parent_campaign: CampaignModel,
        new_name: str,
        retry_config: Optional[dict],
        queued_runs_data: list[dict],
    ) -> CampaignModel:
        """Atomically create a redial child campaign, seed its queued_runs, and
        link the parent.

        - The child inherits `workflow_id`, `source_type`, `source_id`,
          `created_by`, `organization_id`, and orchestrator settings
          (`max_concurrency`, `schedule_config`, `circuit_breaker`) from the
          parent. `parent_campaign_id` is stored in the child's
          orchestrator_metadata.
        - `queued_runs_data` should be pre-built dicts with campaign_id set to 0
          (will be replaced once the child id is known).
        - Parent's orchestrator_metadata gets `redialed_campaign_id` set.
        - All inserts/updates happen in a single transaction.
        """
        async with self.async_session() as session:
            # The route's detached parent can predate another redial request.
            parent_row = await session.scalar(
                select(CampaignModel)
                .where(CampaignModel.id == parent_campaign.id)
                .with_for_update()
            )
            if parent_row is None:
                raise ValueError(f"Campaign {parent_campaign.id} not found")

            parent_meta = dict(parent_row.orchestrator_metadata or {})
            if parent_meta.get("redialed_campaign_id"):
                raise ValueError(f"Campaign {parent_row.id} has already been redialed")

            child_meta = {
                k: v
                for k, v in parent_meta.items()
                if k
                in (
                    "max_concurrency",
                    "schedule_config",
                    "circuit_breaker",
                    "traffic_split",
                )
            }
            child_meta["parent_campaign_id"] = parent_row.id

            child = CampaignModel(
                name=new_name,
                workflow_id=parent_row.workflow_id,
                source_type=parent_row.source_type,
                source_id=parent_row.source_id,
                telephony_configuration_id=parent_row.telephony_configuration_id,
                created_by=parent_row.created_by,
                organization_id=parent_row.organization_id,
                retry_config=(
                    retry_config
                    if retry_config
                    else CampaignModel.retry_config.default.arg
                ),
                orchestrator_metadata=child_meta,
                rate_limit_per_second=parent_row.rate_limit_per_second,
                total_rows=len(queued_runs_data),
                source_sync_status="completed",
            )
            session.add(child)
            await session.flush()  # assign child.id

            for data in queued_runs_data:
                data["campaign_id"] = child.id
            session.add_all([QueuedRunModel(**data) for data in queued_runs_data])

            parent_meta["redialed_campaign_id"] = child.id
            parent_row.orchestrator_metadata = parent_meta
            parent_row.updated_at = datetime.now(UTC)

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(child)
            return child

    async def get_redial_candidates(
        self,
        campaign_id: int,
        include_voicemail: bool,
        include_no_answer: bool,
        include_busy: bool,
    ) -> list[dict]:
        """Return root context_variables for subscribers whose LATEST
        workflow_run indicates the call should be redialed.

        A subscriber (identified by `source_uuid`) is a redial candidate iff
        the latest workflow_run (by created_at) for that source_uuid has a
        `call_tags` entry matching any of the selected failure reasons. Uses
        the root queued_run (retry_count=0) for the original context.
        """
        tag_clauses = []
        if include_voicemail:
            tag_clauses.append(
                "(lr.gathered_context::jsonb -> 'call_tags') @> '[\"voicemail_detected\"]'::jsonb"
            )
        if include_no_answer:
            tag_clauses.append(
                "(lr.gathered_context::jsonb -> 'call_tags') @> '[\"telephony_no-answer\"]'::jsonb"
            )
        if include_busy:
            tag_clauses.append(
                "(lr.gathered_context::jsonb -> 'call_tags') @> '[\"telephony_busy\"]'::jsonb"
            )

        if not tag_clauses:
            return []

        tag_filter = " OR ".join(tag_clauses)
        # Retries create new queued_runs with suffixed source_uuids linked via
        # parent_queued_run_id, so group by the ROOT queued_run using a
        # recursive walk and pick the latest workflow_run across the tree.
        sql = text(f"""
            WITH RECURSIVE run_tree AS (
                SELECT id AS root_id, id AS run_id
                FROM queued_runs
                WHERE campaign_id = :cid
                  AND parent_queued_run_id IS NULL
                UNION ALL
                SELECT rt.root_id, q.id
                FROM run_tree rt
                JOIN queued_runs q ON q.parent_queued_run_id = rt.run_id
                WHERE q.campaign_id = :cid
            ),
            latest_run_per_root AS (
                SELECT DISTINCT ON (rt.root_id)
                    rt.root_id,
                    wr.gathered_context
                FROM run_tree rt
                JOIN workflow_runs wr
                  ON wr.queued_run_id = rt.run_id
                 AND wr.campaign_id = :cid
                ORDER BY rt.root_id, wr.created_at DESC
            )
            SELECT q0.source_uuid, q0.context_variables
            FROM queued_runs q0
            JOIN latest_run_per_root lr ON lr.root_id = q0.id
            WHERE q0.campaign_id = :cid
              AND ({tag_filter})
            """)

        async with self.async_session() as session:
            result = await session.execute(sql, {"cid": campaign_id})
            return [
                {"source_uuid": row[0], "context_variables": row[1]}
                for row in result.all()
            ]

    async def get_campaign_by_id(self, campaign_id: int) -> Optional[CampaignModel]:
        """Get campaign by ID without organization check (for internal use)"""
        async with self.async_session() as session:
            query = select(CampaignModel).where(CampaignModel.id == campaign_id)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def update_campaign(self, campaign_id: int, **kwargs) -> CampaignModel:
        """Update campaign with arbitrary fields"""
        async with self.async_session() as session:
            query = select(CampaignModel).where(CampaignModel.id == campaign_id)
            result = await session.execute(query)
            campaign = result.scalar_one_or_none()

            if not campaign:
                raise ValueError(f"Campaign {campaign_id} not found")

            # Update fields
            for key, value in kwargs.items():
                if hasattr(campaign, key):
                    setattr(campaign, key, value)

            campaign.updated_at = datetime.now(UTC)

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(campaign)
        return campaign

    async def finish_campaign_source_sync(
        self, campaign_id: int, organization_id: int, rows_synced: int
    ) -> str:
        """Record successful source sync without overriding an accepted pause."""
        async with self.async_session() as session:
            campaign = await session.scalar(
                select(CampaignModel)
                .where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                )
                .with_for_update()
            )
            if campaign is None:
                raise ValueError(f"Campaign {campaign_id} not found")

            now = datetime.now(UTC)
            campaign.source_sync_status = "completed"
            campaign.source_last_synced_at = now
            campaign.updated_at = now
            if campaign.state in {"syncing", "running"}:
                campaign.state = "running" if rows_synced else "completed"
                if not rows_synced:
                    campaign.completed_at = now

            state = campaign.state
            await session.commit()
            return state

    async def update_campaign_settings(
        self,
        campaign_id: int,
        organization_id: int,
        *,
        settings: dict,
        metadata_patch: dict,
        traffic_split: TrafficSplitRequest | None = None,
    ) -> CampaignModel:
        """Merge settings against the locked row, never a detached JSON snapshot."""
        from api.services.campaign.traffic_split import build_split, primary_workflow_id

        async with self.async_session() as session:
            campaign = await session.scalar(
                select(CampaignModel)
                .where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                )
                .with_for_update()
            )
            if campaign is None:
                raise ValueError("Campaign not found")
            if campaign.state in {"completed", "failed"}:
                raise ValueError(f"Cannot update a {campaign.state} campaign")
            for key, value in settings.items():
                setattr(campaign, key, value)
            metadata = dict(campaign.orchestrator_metadata or {})
            for key, value in metadata_patch.items():
                if value is None:
                    metadata.pop(key, None)
                else:
                    metadata[key] = value
            if traffic_split is not None:
                split = build_split(traffic_split, metadata.get("traffic_split"))
                metadata["traffic_split"] = split
                campaign.workflow_id = primary_workflow_id(split)
            campaign.orchestrator_metadata = metadata
            campaign.updated_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(campaign)
            return campaign

    async def get_campaign_variant_labels(
        self, workflow_ids: list[int], organization_id: int
    ) -> dict:
        """Batch-load names and version numbers without loading workflow graphs."""
        if not workflow_ids:
            return {}
        async with self.async_session() as session:
            result = await session.execute(
                select(
                    WorkflowModel.id,
                    WorkflowModel.name,
                    WorkflowDefinitionModel.id.label("definition_id"),
                    WorkflowDefinitionModel.version_number,
                )
                .outerjoin(
                    WorkflowDefinitionModel,
                    WorkflowDefinitionModel.workflow_id == WorkflowModel.id,
                )
                .where(
                    WorkflowModel.id.in_(workflow_ids),
                    WorkflowModel.organization_id == organization_id,
                )
            )
            labels = {}
            for row in result:
                label = labels.setdefault(row.id, {"name": row.name, "versions": {}})
                if row.definition_id is not None:
                    label["versions"][row.definition_id] = row.version_number
            return labels

    async def get_campaign_traffic_counts(
        self, campaign_id: int, organization_id: int
    ) -> list[dict]:
        attribution = WorkflowRunModel.extra["campaign_traffic_split"]
        variant = attribution["variant_id"].as_string()
        pinned = attribution["workflow_definition_id"].as_integer()
        outcome = func.coalesce(
            func.nullif(
                WorkflowRunModel.gathered_context[
                    "mapped_call_disposition"
                ].as_string(),
                "",
            ),
            WorkflowRunModel.gathered_context["call_disposition"].as_string(),
            WorkflowRunModel.gathered_context["call_status"].as_string(),
            "unknown",
        )
        async with self.async_session() as session:
            result = await session.execute(
                select(
                    variant.label("variant_id"),
                    pinned.label("pinned_id"),
                    WorkflowRunModel.workflow_id,
                    WorkflowRunModel.definition_id,
                    WorkflowRunModel.state,
                    outcome.label("outcome"),
                    func.count().label("attempts"),
                    func.sum(
                        case((WorkflowRunModel.is_completed.is_(True), 1), else_=0)
                    ).label("completed"),
                )
                .join(CampaignModel, CampaignModel.id == WorkflowRunModel.campaign_id)
                .join(WorkflowModel, WorkflowModel.id == WorkflowRunModel.workflow_id)
                .where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                    WorkflowModel.organization_id == organization_id,
                    # Keep legacy/uncertain attempts; only skip known undialed setups.
                    func.coalesce(
                        WorkflowRunModel.logs["campaign_dispatch"][
                            "outcome"
                        ].as_string(),
                        "unknown",
                    )
                    != "not_started",
                )
                .group_by(
                    variant,
                    pinned,
                    WorkflowRunModel.workflow_id,
                    WorkflowRunModel.definition_id,
                    WorkflowRunModel.state,
                    outcome,
                )
            )
            return [dict(row) for row in result.mappings()]

    @asynccontextmanager
    async def campaign_resume_transition(self, campaign_id: int, organization_id: int):
        """Keep provider pauses serialized with reset and the transition to running."""
        async with self.async_session() as session:
            campaign = await session.scalar(
                select(CampaignModel)
                .where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                )
                .with_for_update()
            )
            if campaign is None:
                raise ValueError(f"Campaign {campaign_id} not found")
            if campaign.state != "paused":
                raise ValueError(
                    "Campaign must be in 'paused' state to resume, "
                    f"current state: {campaign.state}"
                )
            yield
            campaign.state = "running"
            campaign.updated_at = datetime.now(UTC)
            await session.commit()

    async def pause_campaign_for_provider_error(
        self,
        organization_id: int,
        workflow_run_id: int,
        *,
        provider: str,
        service: str,
        status_code: int,
    ) -> Optional[int]:
        """Pause only the failing run's campaign and save the reason atomically.

        The ordinary campaign state is the block; resuming it clears the block.
        Row locking prevents duplicate pause entries from concurrent failures.
        """
        async with self.async_session() as session:
            campaign = await session.scalar(
                select(CampaignModel)
                .join(
                    WorkflowRunModel, WorkflowRunModel.campaign_id == CampaignModel.id
                )
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(
                    WorkflowRunModel.id == workflow_run_id,
                    WorkflowModel.organization_id == organization_id,
                    CampaignModel.organization_id == organization_id,
                )
                .with_for_update(of=CampaignModel)
            )
            # Check state only after acquiring the lock. A concurrent resume
            # can still have the row paused while resetting its Redis window.
            if campaign is None or campaign.state not in ("running", "syncing"):
                return None
            now = datetime.now(UTC)
            campaign.state = "paused"
            campaign.updated_at = now
            campaign.logs = [
                *(campaign.logs or []),
                {
                    "ts": now.isoformat(),
                    "level": "warning",
                    "event": "provider_error_circuit_breaker_tripped",
                    "message": f"Paused: {provider} {service} returned HTTP {status_code}. Fix the provider issue, then resume the campaign.",
                    "details": {
                        "workflow_run_id": workflow_run_id,
                        "provider": provider,
                        "service": service,
                        "status_code": status_code,
                    },
                },
            ]
            campaign_id = campaign.id
            await session.commit()
            return campaign_id

    async def record_campaign_batch_failure(
        self,
        campaign_id: int,
        organization_id: int,
        *,
        error: str,
        max_consecutive: int,
    ) -> Optional[int]:
        """Count a failed batch and pause the campaign once too many failed in a row.

        Returns the number of consecutive failures, or None if the campaign is not
        running. Pausing clears the count, so a resumed campaign starts afresh.
        """
        async with self.async_session() as session:
            campaign = await session.scalar(
                select(CampaignModel)
                .where(
                    CampaignModel.id == campaign_id,
                    CampaignModel.organization_id == organization_id,
                )
                .with_for_update()
            )
            if campaign is None or campaign.state != "running":
                return None

            now = datetime.now(UTC)
            metadata = dict(campaign.orchestrator_metadata or {})
            failures = metadata.pop(BATCH_FAILURE_COUNT_KEY, 0) + 1
            if failures < max_consecutive:
                metadata[BATCH_FAILURE_COUNT_KEY] = failures
            else:
                campaign.state = "paused"
                campaign.logs = [
                    *(campaign.logs or []),
                    {
                        "ts": now.isoformat(),
                        "level": "error",
                        "event": "batch_failures_paused",
                        "message": (
                            f"Campaign paused after {failures} failed batches in a "
                            f"row. Resume it to continue. Last error: {error}"
                        ),
                        "details": {
                            "error": error,
                            "consecutive_failures": failures,
                        },
                    },
                ]
            campaign.orchestrator_metadata = metadata
            campaign.updated_at = now
            await session.commit()
            return failures

    async def append_campaign_log(
        self,
        campaign_id: int,
        level: str,
        event: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Append a timestamped entry to the campaign's logs JSON array.

        Uses a SQL-side jsonb concat so concurrent writers do not clobber
        each other's entries.
        """
        entry: Dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": level,
            "event": event,
            "message": message,
        }
        if details:
            entry["details"] = details

        async with self.async_session() as session:
            await session.execute(
                text(
                    "UPDATE campaigns "
                    "SET logs = (logs::jsonb || CAST(:entry AS jsonb))::json, "
                    "    updated_at = :now "
                    "WHERE id = :campaign_id"
                ),
                {
                    # Hand-serialized, so the engine's serializer does not see
                    # it; jsonb rejects a NUL in a message or its details.
                    "entry": json_serializer([entry]),
                    "now": datetime.now(UTC),
                    "campaign_id": campaign_id,
                },
            )
            try:
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def increment_campaign_metadata_counter(
        self, campaign_id: int, key: str
    ) -> int:
        """Atomically increment an integer field in campaign orchestrator_metadata."""
        async with self.async_session() as session:
            result = await session.execute(
                text(
                    "UPDATE campaigns "
                    "SET orchestrator_metadata = ("
                    "        COALESCE(orchestrator_metadata::jsonb, '{}'::jsonb) "
                    "        || jsonb_build_object("
                    "            :key, "
                    "            COALESCE((orchestrator_metadata::jsonb ->> :key)::int, 0) + 1"
                    "        )"
                    "    )::json, "
                    "    updated_at = :now "
                    "WHERE id = :campaign_id "
                    "RETURNING (orchestrator_metadata::jsonb ->> :key)::int"
                ),
                {
                    "campaign_id": campaign_id,
                    "key": key,
                    "now": datetime.now(UTC),
                },
            )
            attempt = result.scalar_one()
            try:
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            return attempt

    async def reset_campaign_metadata_counter(self, campaign_id: int, key: str) -> None:
        """Remove a counter field from campaign orchestrator_metadata."""
        async with self.async_session() as session:
            await session.execute(
                text(
                    "UPDATE campaigns "
                    "SET orchestrator_metadata = ("
                    "        COALESCE(orchestrator_metadata::jsonb, '{}'::jsonb) - :key"
                    "    )::json, "
                    "    updated_at = :now "
                    "WHERE id = :campaign_id"
                ),
                {
                    "campaign_id": campaign_id,
                    "key": key,
                    "now": datetime.now(UTC),
                },
            )
            try:
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    # QueuedRun methods
    async def bulk_create_queued_runs(self, queued_runs_data: list[dict]) -> None:
        """Bulk create queued runs"""
        async with self.async_session() as session:
            queued_runs = [QueuedRunModel(**data) for data in queued_runs_data]
            session.add_all(queued_runs)
            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e

    async def update_queued_run(self, queued_run_id: int, **kwargs) -> QueuedRunModel:
        """Update queued run"""
        async with self.async_session() as session:
            query = select(QueuedRunModel).where(QueuedRunModel.id == queued_run_id)
            result = await session.execute(query)
            queued_run = result.scalar_one_or_none()

            if not queued_run:
                raise ValueError(f"QueuedRun {queued_run_id} not found")

            # Update fields
            for key, value in kwargs.items():
                if hasattr(queued_run, key):
                    setattr(queued_run, key, value)

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(queued_run)
            return queued_run

    async def return_processing_queued_runs_without_workflow(
        self, queued_run_ids: list[int]
    ) -> int:
        """Return claims unless a run may have contacted its telephony provider.

        A previous cancelled setup can leave a workflow history row. Its explicit
        not_started outcome must not strand later claims waiting for capacity.
        """
        if not queued_run_ids:
            return 0

        workflow_exists = self._possibly_dispatched_workflow_exists()
        async with self.async_session() as session:
            result = await session.execute(
                update(QueuedRunModel)
                .where(
                    QueuedRunModel.id.in_(queued_run_ids),
                    QueuedRunModel.state == "processing",
                    ~workflow_exists,
                )
                .values(state="queued", claimed_at=None)
            )
            try:
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            return result.rowcount or 0

    async def count_queued_runs(
        self, campaign_id: int, state: Optional[str] = None
    ) -> int:
        """Count queued runs, optionally filtered by state"""
        async with self.async_session() as session:
            query = select(func.count(QueuedRunModel.id)).where(
                QueuedRunModel.campaign_id == campaign_id
            )
            if state:
                query = query.where(QueuedRunModel.state == state)

            result = await session.execute(query)
            return result.scalar() or 0

    async def get_queued_runs_stats_for_campaigns(
        self, campaign_ids: List[int]
    ) -> Dict[int, Dict[str, int]]:
        """Return {campaign_id: {"total": N, "executed": M}} for given campaigns.

        "executed" means queued runs in the "processed" state.
        """
        if not campaign_ids:
            return {}
        async with self.async_session() as session:
            query = (
                select(
                    QueuedRunModel.campaign_id,
                    QueuedRunModel.state,
                    func.count(QueuedRunModel.id),
                )
                .where(QueuedRunModel.campaign_id.in_(campaign_ids))
                .group_by(QueuedRunModel.campaign_id, QueuedRunModel.state)
            )
            result = await session.execute(query)
            stats: Dict[int, Dict[str, int]] = {
                cid: {"total": 0, "executed": 0} for cid in campaign_ids
            }
            for campaign_id, state, count in result.all():
                stats[campaign_id]["total"] += count
                if state == "processed":
                    stats[campaign_id]["executed"] += count
            return stats

    async def get_workflow_runs_by_campaign(
        self, campaign_id: int
    ) -> list[WorkflowRunModel]:
        """Get all workflow runs for a campaign (internal use)"""
        async with self.async_session() as session:
            query = (
                select(WorkflowRunModel)
                .where(WorkflowRunModel.campaign_id == campaign_id)
                .order_by(WorkflowRunModel.created_at)
            )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_completed_runs_for_report(
        self,
        *,
        campaign_id: Optional[int] = None,
        workflow_id: Optional[int] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> list:
        """Get completed workflow runs for a run report CSV.

        Scope the query by exactly one of campaign_id or workflow_id.
        Returns rows with only the columns needed for report generation.
        """
        if (campaign_id is None) == (workflow_id is None):
            raise ValueError("Provide exactly one of campaign_id or workflow_id")

        async with self.async_session() as session:
            conditions = [
                WorkflowRunModel.is_completed.is_(True),
                WorkflowRunModel.usage_info["call_duration_seconds"]
                .as_string()
                .isnot(None),
            ]
            if campaign_id is not None:
                conditions.append(WorkflowRunModel.campaign_id == campaign_id)
            if workflow_id is not None:
                conditions.append(WorkflowRunModel.workflow_id == workflow_id)
            if start_date is not None:
                conditions.append(WorkflowRunModel.created_at >= start_date)
            if end_date is not None:
                conditions.append(WorkflowRunModel.created_at <= end_date)

            query = (
                select(
                    WorkflowRunModel.id,
                    WorkflowRunModel.workflow_id,
                    WorkflowRunModel.definition_id,
                    WorkflowRunModel.campaign_id,
                    WorkflowRunModel.created_at,
                    WorkflowRunModel.call_type,
                    WorkflowRunModel.initial_context,
                    WorkflowRunModel.gathered_context,
                    WorkflowRunModel.cost_info,
                    WorkflowRunModel.usage_info,
                    WorkflowRunModel.public_access_token,
                )
                .where(*conditions)
                .order_by(WorkflowRunModel.created_at.desc())
            )
            result = await session.execute(query)
            return list(result.all())

    async def create_queued_run(
        self,
        campaign_id: int,
        source_uuid: str,
        context_variables: dict,
        state: str = "queued",
        retry_count: int = 0,
        parent_queued_run_id: Optional[int] = None,
        scheduled_for: Optional[datetime] = None,
        retry_reason: Optional[str] = None,
    ) -> QueuedRunModel:
        """Create a single queued run with retry support"""
        async with self.async_session() as session:
            queued_run = QueuedRunModel(
                campaign_id=campaign_id,
                source_uuid=source_uuid,
                context_variables=context_variables,
                state=state,
                retry_count=retry_count,
                parent_queued_run_id=parent_queued_run_id,
                scheduled_for=scheduled_for,
                retry_reason=retry_reason,
            )
            session.add(queued_run)
            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(queued_run)
            return queued_run

    async def get_queued_run_by_id(
        self, queued_run_id: int
    ) -> Optional[QueuedRunModel]:
        """Get a queued run by ID"""
        async with self.async_session() as session:
            query = select(QueuedRunModel).where(QueuedRunModel.id == queued_run_id)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_campaigns_by_status(self, statuses: list[str]) -> list[CampaignModel]:
        """Get campaigns by status"""
        async with self.async_session() as session:
            query = (
                select(CampaignModel)
                .where(
                    CampaignModel.state.in_(statuses),
                    CampaignModel.organization_id.in_(OrganizationModel.active_ids()),
                )
                .order_by(CampaignModel.created_at.desc())
            )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_queued_runs_count(self, campaign_id: int, states: list[str]) -> int:
        """Get count of queued runs for a campaign in specified states"""
        async with self.async_session() as session:
            query = select(func.count(QueuedRunModel.id)).where(
                QueuedRunModel.campaign_id == campaign_id,
                QueuedRunModel.state.in_(states),
            )
            result = await session.execute(query)
            return result.scalar() or 0

    async def get_scheduled_runs_count(
        self,
        campaign_id: int,
        scheduled_before: Optional[datetime] = None,
        scheduled_after: Optional[datetime] = None,
    ) -> int:
        """Get count of scheduled runs for a campaign"""
        async with self.async_session() as session:
            conditions = [
                QueuedRunModel.campaign_id == campaign_id,
                QueuedRunModel.scheduled_for.isnot(None),
                QueuedRunModel.state == "queued",
            ]

            if scheduled_before:
                conditions.append(QueuedRunModel.scheduled_for <= scheduled_before)
            if scheduled_after:
                conditions.append(QueuedRunModel.scheduled_for > scheduled_after)

            query = select(func.count(QueuedRunModel.id)).where(*conditions)
            result = await session.execute(query)
            return result.scalar() or 0

    async def claim_queued_runs_for_processing(
        self,
        campaign_id: int,
        scheduled_before: datetime,
        limit: int = 10,
    ) -> list[QueuedRunModel]:
        """
        Atomically claim queued runs for processing using SELECT FOR UPDATE SKIP LOCKED.

        This method is thread-safe - multiple workers can call it concurrently without
        processing the same runs. It:
        1. Prioritizes scheduled retries that are due
        2. Falls back to regular queued runs if more slots available
        3. Locks selected rows and marks them as 'processing' atomically

        Returns: List of claimed QueuedRunModel objects
        """
        async with self.async_session() as session:
            claimed_runs = []

            # First, get scheduled retries that are due (with lock)
            scheduled_query = (
                select(QueuedRunModel)
                .where(
                    QueuedRunModel.campaign_id == campaign_id,
                    QueuedRunModel.state == "queued",
                    QueuedRunModel.scheduled_for.isnot(None),
                    QueuedRunModel.scheduled_for <= scheduled_before,
                )
                .order_by(QueuedRunModel.scheduled_for)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )

            scheduled_result = await session.execute(scheduled_query)
            scheduled_runs = list(scheduled_result.scalars().all())

            # Mark scheduled runs as processing
            for run in scheduled_runs:
                run.state = "processing"
                run.claimed_at = datetime.now(UTC)
                claimed_runs.append(run)

            remaining_slots = limit - len(scheduled_runs)

            # Then get regular queued runs if we have remaining slots
            if remaining_slots > 0:
                regular_query = (
                    select(QueuedRunModel)
                    .where(
                        QueuedRunModel.campaign_id == campaign_id,
                        QueuedRunModel.state == "queued",
                        QueuedRunModel.scheduled_for.is_(None),
                    )
                    .order_by(func.random())
                    .limit(remaining_slots)
                    .with_for_update(skip_locked=True)
                )

                regular_result = await session.execute(regular_query)
                regular_runs = list(regular_result.scalars().all())

                # Mark regular runs as processing
                for run in regular_runs:
                    run.state = "processing"
                    run.claimed_at = datetime.now(UTC)
                    claimed_runs.append(run)

            # Commit the state changes
            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e

            # Refresh to get updated state
            for run in claimed_runs:
                await session.refresh(run)

            return claimed_runs
