import hashlib
import hmac
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import (
    Float,
    String,
    case,
    cast,
    delete,
    func,
    literal_column,
    or_,
    update,
)
from sqlalchemy.future import select
from sqlalchemy.orm import contains_eager, joinedload, selectinload

from api.db.base_client import BaseDBClient
from api.db.campaign_client import CampaignRetryPlan
from api.db.embed_token_client import (
    EmbedReservation,
    EmbedUsageUnavailable,
    reserve_embed_use,
)
from api.db.filters import apply_workflow_run_filters, get_workflow_run_order_clause
from api.db.models import (
    EmbedSessionModel,
    EmbedTokenModel,
    OrganizationModel,
    UserModel,
    WorkflowDefinitionModel,
    WorkflowModel,
    WorkflowRunModel,
    WorkflowRunTextSessionModel,
)
from api.db.tenant_session import tenant_read
from api.enums import CallType, StorageBackend, WorkflowRunMode, WorkflowRunState
from api.schemas.workflow import WorkflowRunResponseSchema
from api.services.workflow.run_usage_response import format_public_cost_info
from api.utils.recording_artifacts import get_recording_storage_key


def append_unique_tags(existing_tags: object, new_tags: object) -> list:
    """Union two call-tag lists, preserving order and dropping duplicates.

    Every producer of ``call_tags`` appends and none removes, so a union is
    always the intended result of two writers meeting.
    """
    tags = list(existing_tags) if isinstance(existing_tags, list) else []
    for tag in new_tags if isinstance(new_tags, list) else []:
        if tag not in tags:
            tags.append(tag)
    return tags


def merge_run_extra(stored_extra: dict | None, extra: dict) -> dict:
    """Merge ``extra`` keys into a run's stored ``extra``.

    A pending ``workflow_completion`` only initializes the completion record:
    repeating it must not reset a worker's progress on a record already there.
    """
    stored_extra = stored_extra or {}
    updates = dict(extra)
    completion_update = updates.get("workflow_completion") or {}
    if (
        stored_extra.get("workflow_completion")
        and completion_update.get("status") == "pending"
    ):
        updates.pop("workflow_completion")
    return {**stored_extra, **updates}


# Mechanical outcomes that mean the call itself broke, as opposed to one that
# simply was not answered (busy, no-answer, canceled). Recorded on a run as
# `call_status` and, until a business outcome refines it, `call_disposition`.
FAILED_CALL_STATUSES = ("error", "failed", "pipeline_error", "unexpected_error")

# Upper bound on the rows one call-statistics read aggregates over.
MAX_CALL_STATS_ROWS = 2000

_PIPELINE_ERROR_EVENT = "rtf-pipeline-error"


def _voice_run_modes() -> list[str]:
    # Allowlist of real voice modes, derived from the enum so new transports
    # are picked up automatically. A denylist misses the historical uppercase
    # "CHAT" value (WorkflowRunMode.CHAT).
    return [
        m.value
        for m in WorkflowRunMode
        if m not in (WorkflowRunMode.TEXTCHAT, WorkflowRunMode.CHAT)
    ]


def _json_text(column, *path: str | int):
    """`column -> a -> b ->> c` as text, safe to select as well as filter on."""
    expression = column
    for key in path[:-1]:
        expression = expression.op("->")(key)
    return expression.op("->>", return_type=String())(path[-1])


def _failed_run_condition():
    """Runs that were rejected before starting or ended on an error.

    Read from the recorded outcome alone: a call ended by a fatal pipeline
    error is recorded with the ``pipeline_error`` disposition, so this does
    not have to parse the event log of every run it scans.
    """
    return or_(
        _json_text(WorkflowRunModel.gathered_context, "error").isnot(None),
        _json_text(WorkflowRunModel.gathered_context, "call_status").in_(
            FAILED_CALL_STATUSES
        ),
        _json_text(WorkflowRunModel.gathered_context, "call_disposition").in_(
            FAILED_CALL_STATUSES
        ),
    )


def _voice_run_filters(
    workflow_id: int,
    organization_id: int,
    *,
    min_duration_seconds: float = 0,
    disposition_filter: Optional[str] = None,
    failed_only: bool = False,
    since: Optional[datetime] = None,
    call_type: Optional[str] = None,
) -> list:
    """WHERE clauses shared by the call list and the call statistics."""
    filters = [
        WorkflowRunModel.workflow_id == workflow_id,
        WorkflowModel.organization_id == organization_id,
        WorkflowRunModel.is_completed.is_(True),
        WorkflowRunModel.mode.in_(_voice_run_modes()),
    ]
    if min_duration_seconds > 0:
        filters.append(
            cast(
                WorkflowRunModel.usage_info.op("->>")("call_duration_seconds"),
                Float,
            )
            >= min_duration_seconds
        )
    if disposition_filter:
        filters.append(
            WorkflowRunModel.gathered_context.op("->>")("mapped_call_disposition")
            == disposition_filter
        )
    if failed_only:
        filters.append(_failed_run_condition())
    if since is not None:
        filters.append(WorkflowRunModel.created_at >= since)
    if call_type:
        filters.append(WorkflowRunModel.call_type == call_type)
    return filters


def _pipeline_errors(events: object) -> list[dict]:
    """Payloads of the pipeline-error events in a run's persisted event log."""
    if not isinstance(events, list):
        return []
    return [
        event.get("payload") or {}
        for event in events
        if isinstance(event, dict) and event.get("type") == _PIPELINE_ERROR_EVENT
    ]


def _duration_value(value: object) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class DuplicateInboundCall(Exception):
    """Another worker already persisted this provider call."""


# Longer than the 20 minute hard call ceiling. A live worker renews this
# deadline and the sweeper still checks capacity and provider state.
VOICE_RECOVERY_GRACE = timedelta(minutes=30)


# Match idx_workflow_runs_call_id even when the driver reuses a generic
# prepared plan. Only the JSON key is constant. The call ID remains bound.
_CARRIER_CALL_ID = WorkflowRunModel.gathered_context.op("->>", return_type=String)(
    literal_column("'call_id'")
)


def matches_outbound_attempt(run: WorkflowRunModel, token: str) -> bool:
    """The provider must return the exact marker sent with the original attempt."""
    if not token:
        return False
    digest = (getattr(run, "extra", None) or {}).get("outbound_attempt_digest")
    if digest:
        return isinstance(digest, str) and hmac.compare_digest(
            digest.encode(), hashlib.sha256(token.encode()).hexdigest().encode()
        )
    # Pending placements from before the shared attempt format.
    legacy = (run.gathered_context or {}).get("call_recovery_token")
    return isinstance(legacy, str) and hmac.compare_digest(
        legacy.encode(), token.encode()
    )


class WorkflowRunClient(BaseDBClient):
    async def create_workflow_run(
        self,
        name: str,
        workflow_id: int,
        mode: str,
        user_id: int | None,
        call_type: CallType = CallType.OUTBOUND,
        initial_context: dict = None,
        gathered_context: dict = None,
        logs: dict = None,
        campaign_id: int = None,
        queued_run_id: int = None,
        organization_id: int | None = None,
        definition_id: int | None = None,
        use_draft: bool = False,
        campaign_traffic_split: dict | None = None,
        model_configuration_overrides: dict | None = None,
        recoverable_voice: bool = False,
        outbound_attempt_digest: str | None = None,
        inbound_config_scope: bool = False,
        embed: EmbedReservation | None = None,
    ) -> WorkflowRunModel:
        """Create a run scoped to a workspace or an explicitly supplied legacy user."""
        if organization_id is None and user_id is None:
            raise ValueError("Missing workflow scope")
        async with self.async_session() as session:
            workflow_query = (
                select(WorkflowModel)
                .options(joinedload(WorkflowModel.user))
                .where(
                    WorkflowModel.id == workflow_id,
                    WorkflowModel.organization_id.in_(OrganizationModel.active_ids()),
                )
            )
            if organization_id is not None:
                workflow_query = workflow_query.where(
                    WorkflowModel.organization_id == organization_id
                )
            elif user_id is not None:
                workflow_query = workflow_query.where(WorkflowModel.user_id == user_id)

            workflow = await session.execute(workflow_query)
            workflow = workflow.scalars().first()
            if not workflow:
                raise ValueError(f"Workflow with ID {workflow_id} not found")

            if call_type == CallType.INBOUND and "call_id" in (gathered_context or {}):
                call_id = gathered_context["call_id"]
                if not call_id:
                    raise ValueError("Missing inbound call ID")
                # Some PBXs issue local channel IDs. For globally unique IDs
                # keep the same lock key across rolling worker upgrades.
                key = f"{mode}:{call_id}"
                duplicate = select(WorkflowRunModel.id).where(
                    WorkflowRunModel.mode == mode,
                    _CARRIER_CALL_ID == call_id,
                )
                if inbound_config_scope:
                    config_id = (initial_context or {}).get(
                        "telephony_configuration_id"
                    )
                    if not config_id:
                        raise ValueError("Missing inbound configuration")
                    key = f"{mode}:{config_id}:{call_id}"
                    duplicate = duplicate.where(
                        WorkflowRunModel.initial_context[
                            "telephony_configuration_id"
                        ].as_string()
                        == str(config_id)
                    )
                await session.execute(
                    select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0)))
                )
                if await session.scalar(duplicate.limit(1)) is not None:
                    raise DuplicateInboundCall()

            if definition_id is not None:
                definition_result = await session.execute(
                    select(WorkflowDefinitionModel.id).where(
                        WorkflowDefinitionModel.id == definition_id,
                        WorkflowDefinitionModel.workflow_id == workflow.id,
                    )
                )
                if definition_result.scalar_one_or_none() is None:
                    raise ValueError(
                        f"Workflow definition {definition_id} does not belong to "
                        f"workflow {workflow.id}"
                    )

            # Get the current storage backend based on ENABLE_AWS_S3 flag
            current_backend = StorageBackend.get_current_backend()

            if embed and not await reserve_embed_use(
                session,
                embed.token_id,
                organization_id,
                workflow_id=workflow_id,
                creator_id=user_id,
            ):
                raise EmbedUsageUnavailable()

            deadline = None
            if mode == WorkflowRunMode.SMALLWEBRTC.value:
                deadline = (
                    embed.expires_at
                    if embed
                    else datetime.now(UTC) + timedelta(hours=1)
                )
            elif recoverable_voice and not campaign_id:
                deadline = datetime.now(UTC) + VOICE_RECOVERY_GRACE

            new_run = WorkflowRunModel(
                voice_recovery_at=deadline,
                annotations={"embed": {"source": "embed_widget", "modality": "text"}}
                if embed and mode == WorkflowRunMode.TEXTCHAT.value
                else (embed.annotations if embed else None) or {},
                name=name,
                workflow=workflow,
                mode=mode,
                definition_id=definition_id,
                initial_context=initial_context or {},
                model_configuration_overrides=model_configuration_overrides,
                gathered_context=gathered_context or {},
                logs=logs or {},
                campaign_id=campaign_id,
                queued_run_id=queued_run_id,
                storage_backend=current_backend.value,
                call_type=call_type.value,
                extra={
                    "use_draft": use_draft,
                    **(
                        {"outbound_attempt_digest": outbound_attempt_digest}
                        if outbound_attempt_digest
                        else {}
                    ),
                    **(
                        {"campaign_traffic_split": campaign_traffic_split}
                        if campaign_traffic_split
                        else {}
                    ),
                },
            )
            session.add(new_run)
            if embed:
                session.add(
                    EmbedSessionModel(
                        workflow_run=new_run,
                        session_token=embed.session_token,
                        embed_token_id=embed.token_id,
                        client_ip=embed.client_ip,
                        user_agent=embed.user_agent,
                        origin=embed.origin,
                        expires_at=embed.expires_at,
                    )
                )
            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(new_run)
        return new_run

    async def store_model_configuration_snapshot_if_absent(
        self, run_id: int, organization_id: int, snapshot: dict
    ) -> dict:
        """Pin a run's resolved model configuration once; return what is pinned.

        Two workers authorizing the same run resolve the same inputs, but the
        resolve picks among pooled credentials, so the first write wins and the
        other caller executes the stored choice rather than its own.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(
                    WorkflowRunModel.id == run_id,
                    WorkflowModel.organization_id == organization_id,
                )
                .with_for_update(of=WorkflowRunModel)
            )
            run = result.scalar_one_or_none()
            if run is None:
                raise ValueError("Workflow run not found")
            if run.model_configuration_snapshot:
                return run.model_configuration_snapshot
            run.model_configuration_snapshot = snapshot
            await session.commit()
            return snapshot

    async def mark_workflow_run_running(
        self, run_id: int, organization_id: int
    ) -> bool:
        """Move a run from initialized to running; return whether it moved.

        Only an initialized run moves, so a terminal status that landed first
        is never reopened.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(
                    WorkflowRunModel.id == run_id,
                    WorkflowModel.organization_id == organization_id,
                )
                .with_for_update(of=WorkflowRunModel)
            )
            run = result.scalar_one_or_none()
            if (
                run is None
                or run.is_completed
                or run.state != WorkflowRunState.INITIALIZED.value
            ):
                return False
            run.state = WorkflowRunState.RUNNING.value
            if run.voice_recovery_at is not None:
                run.voice_recovery_at = datetime.now(UTC) + VOICE_RECOVERY_GRACE
            await session.commit()
            return True

    async def due_voice_runs(self, limit: int = 50):
        """Cross-workspace worker queue. All writes recheck owner and deadline."""
        async with self.async_session() as session:
            rows = await session.execute(
                select(
                    WorkflowRunModel.id,
                    WorkflowModel.organization_id,
                    WorkflowRunModel.voice_recovery_at,
                )
                .join(WorkflowModel, WorkflowModel.id == WorkflowRunModel.workflow_id)
                .where(
                    WorkflowRunModel.is_completed.is_(False),
                    WorkflowRunModel.voice_recovery_at <= func.now(),
                    # Campaign runs have no deadline until the terminal
                    # callback has been recorded. The handler may have exited
                    # before closing an initialized run or saving a retry.
                    WorkflowModel.organization_id.in_(OrganizationModel.active_ids()),
                )
                .order_by(WorkflowRunModel.voice_recovery_at, WorkflowRunModel.id)
                .limit(limit)
            )
            return rows.all()

    async def renew_voice_deadline(
        self, run_id: int, organization_id: int, *, expected: datetime | None = None
    ):
        """Extend a live worker's lease or defer a specific failed recovery check."""
        stmt = update(WorkflowRunModel).where(
            WorkflowRunModel.id == run_id,
            WorkflowRunModel.workflow.has(
                WorkflowModel.organization_id == organization_id
            ),
            WorkflowRunModel.is_completed.is_(False),
            WorkflowRunModel.voice_recovery_at.is_not(None),
        )
        if expected is not None:
            stmt = stmt.where(WorkflowRunModel.voice_recovery_at == expected)
        else:
            stmt = stmt.where(WorkflowRunModel.state == WorkflowRunState.RUNNING.value)
        async with self.async_session() as session:
            await session.execute(
                stmt.values(voice_recovery_at=datetime.now(UTC) + VOICE_RECOVERY_GRACE)
            )
            await session.commit()

    async def close_unstarted_session(
        self,
        run_id: int,
        organization_id: int,
        *,
        expected_deadline: datetime | None = None,
    ) -> bool:
        """Silently retire a denied chat or unused browser session and return its use once."""
        async with self.async_session() as session:
            run = await session.scalar(
                select(WorkflowRunModel)
                .where(
                    WorkflowRunModel.id == run_id,
                    WorkflowRunModel.workflow.has(
                        WorkflowModel.organization_id == organization_id
                    ),
                    WorkflowRunModel.is_completed.is_(False),
                    WorkflowRunModel.state == WorkflowRunState.INITIALIZED.value,
                    WorkflowRunModel.mode
                    == (
                        WorkflowRunMode.SMALLWEBRTC.value
                        if expected_deadline
                        else WorkflowRunMode.TEXTCHAT.value
                    ),
                )
                .with_for_update()
            )
            if run is None or (
                expected_deadline and run.voice_recovery_at != expected_deadline
            ):
                return False
            run.is_completed = True
            run.state = WorkflowRunState.COMPLETED.value
            run.gathered_context = {
                **(run.gathered_context or {}),
                "call_status": "canceled",
                "call_disposition": "agent_not_started",
            }
            tokens = await session.scalars(
                delete(EmbedSessionModel)
                .where(EmbedSessionModel.workflow_run_id == run_id)
                .returning(EmbedSessionModel.embed_token_id)
            )
            token_ids = list(tokens)
            if not token_ids and run.mode == WorkflowRunMode.TEXTCHAT.value:
                # A denied editor session has only a pending greeting. Do not
                # expose it through the request-id recovery endpoint.
                await session.execute(
                    delete(WorkflowRunTextSessionModel).where(
                        WorkflowRunTextSessionModel.workflow_run_id == run_id
                    )
                )
            if token_ids:
                await session.execute(
                    update(EmbedTokenModel)
                    .where(
                        EmbedTokenModel.id.in_(token_ids),
                        EmbedTokenModel.organization_id == organization_id,
                        EmbedTokenModel.workflow_id == run.workflow_id,
                        EmbedTokenModel.usage_count > 0,
                    )
                    .values(usage_count=EmbedTokenModel.usage_count - 1)
                )
            await session.commit()
            return True

    async def complete_workflow_run_if_initialized(
        self,
        run_id: int,
        organization_id: int,
        *,
        gathered_context: dict,
        call_tags: list[str],
        usage_info: dict,
    ) -> bool:
        """Close a run that never left initialized; return whether it closed.

        The counterpart of ``mark_workflow_run_running``: both take the row
        lock and only move an initialized run, so exactly one of "the pipeline
        started" and "the call ended before it could" wins.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(
                    WorkflowRunModel.id == run_id,
                    WorkflowModel.organization_id == organization_id,
                )
                .with_for_update(of=WorkflowRunModel)
            )
            run = result.scalar_one_or_none()
            if (
                run is None
                or run.is_completed
                or run.state != WorkflowRunState.INITIALIZED.value
            ):
                return False
            existing = run.gathered_context or {}
            run.gathered_context = {
                **existing,
                **gathered_context,
                "call_tags": append_unique_tags(existing.get("call_tags"), call_tags),
            }
            run.usage_info = usage_info
            run.is_completed = True
            run.state = WorkflowRunState.COMPLETED.value
            await session.commit()
            return True

    async def get_workflow_run_answer_state(self, run_id: int) -> tuple | None:
        """``(is_completed, gathered_context, logs)`` for one run, or ``None``.

        A three-column read for callers that poll while a call is ringing and
        need neither the workflow nor its owner.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(
                    WorkflowRunModel.is_completed,
                    WorkflowRunModel.gathered_context,
                    WorkflowRunModel.logs,
                ).where(WorkflowRunModel.id == run_id)
            )
            row = result.first()
            return tuple(row) if row else None

    async def get_all_workflow_runs(self) -> list[WorkflowRunModel]:
        async with self.async_session() as session:
            result = await session.execute(select(WorkflowRunModel))
            return result.scalars().all()

    async def get_workflow_runs_for_superadmin(
        self,
        limit: int = 50,
        offset: int = 0,
        filters: Optional[List[Dict[str, Any]]] = None,
        sort_by: Optional[str] = None,
        sort_order: str = "desc",
    ) -> tuple[list[dict], int]:
        """
        Get paginated workflow runs for superadmin with organization information.
        Returns tuple of (workflow_runs, total_count).

        Args:
            sort_by: Field to sort by ('duration', 'created_at', etc.)
            sort_order: 'asc' or 'desc'
        """
        async with self.async_session() as session:
            # Build base query with joins
            base_query = (
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .outerjoin(UserModel, WorkflowModel.user_id == UserModel.id)
                .outerjoin(
                    OrganizationModel,
                    WorkflowModel.organization_id == OrganizationModel.id,
                )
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
                    contains_eager(WorkflowRunModel.workflow).contains_eager(
                        WorkflowModel.organization
                    ),
                )
                .order_by(order_clause, WorkflowRunModel.id.desc())
                .limit(limit)
                .offset(offset)
            )
            workflow_runs = result.scalars().all()

            # Format the response
            formatted_runs = []
            for run in workflow_runs:
                organization = run.workflow.organization
                formatted_runs.append(
                    {
                        "id": run.id,
                        "name": run.name,
                        "workflow_id": run.workflow_id,
                        "workflow_name": run.workflow.name if run.workflow else None,
                        "user_id": run.workflow.user_id if run.workflow else None,
                        "organization_id": organization.id if organization else None,
                        "organization_name": (
                            organization.provider_id if organization else None
                        ),
                        "mode": run.mode,
                        "is_completed": run.is_completed,
                        "recording_url": run.recording_url,
                        "transcript_url": run.transcript_url,
                        "user_recording_url": get_recording_storage_key(
                            run.extra, "user"
                        ),
                        "bot_recording_url": get_recording_storage_key(
                            run.extra, "bot"
                        ),
                        "usage_info": run.usage_info,
                        "cost_info": run.cost_info,
                        "initial_context": run.initial_context,
                        "gathered_context": run.gathered_context,
                        "created_at": run.created_at,
                    }
                )

            return formatted_runs, total_count

    async def get_prompt_replay_runs(
        self, workflow_id: int, organization_id: int, limit: int = 10
    ):
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(
                    WorkflowModel.organization_id == organization_id,
                    WorkflowRunModel.workflow_id == workflow_id,
                    WorkflowRunModel.is_completed.is_(True),
                )
                .order_by(
                    WorkflowRunModel.created_at.desc(), WorkflowRunModel.id.desc()
                )
                .limit(min(max(limit, 1), 500))
            )
            return list(result.scalars().all())

    async def get_workflow_run(
        self, run_id: int, user_id: int = None, organization_id: int = None
    ) -> WorkflowRunModel | None:
        async with tenant_read(self.async_session, organization_id) as session:
            query = (
                select(WorkflowRunModel)
                .options(
                    selectinload(WorkflowRunModel.definition),
                    contains_eager(WorkflowRunModel.workflow).load_only(
                        WorkflowModel.organization_id
                    ),
                )
                .join(WorkflowRunModel.workflow)
            )

            if organization_id:
                # Filter by organization_id when provided
                query = query.where(
                    WorkflowRunModel.id == run_id,
                    WorkflowModel.organization_id == organization_id,
                )
            elif user_id:
                # Fallback to user_id for backwards compatibility
                query = query.where(
                    WorkflowRunModel.id == run_id,
                    WorkflowModel.user_id == user_id,
                )
            else:
                query = query.where(WorkflowRunModel.id == run_id)

            result = await session.execute(query)
            return result.scalars().first()

    async def get_workflow_run_by_id(self, run_id: int) -> WorkflowRunModel | None:
        """Get workflow run by ID without user filtering - for background tasks"""
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel)
                .options(
                    joinedload(WorkflowRunModel.workflow).joinedload(WorkflowModel.user)
                )
                .where(WorkflowRunModel.id == run_id)
            )
            return result.scalars().first()

    async def get_workflow_run_configurations(
        self, run_id: int, organization_id: int
    ) -> dict:
        """Load the immutable workflow configuration snapshot for one run."""

        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowDefinitionModel.workflow_configurations)
                .join(
                    WorkflowRunModel,
                    WorkflowRunModel.definition_id == WorkflowDefinitionModel.id,
                )
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(
                    WorkflowRunModel.id == run_id,
                    WorkflowModel.organization_id == organization_id,
                )
            )
            return result.scalar_one_or_none() or {}

    async def get_organization_id_by_workflow_run_id(
        self, run_id: int | None
    ) -> int | None:
        """Resolve organization_id from a workflow run via workflow.user."""
        if not run_id:
            return None
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowModel.organization_id)
                .join(
                    WorkflowRunModel, WorkflowRunModel.workflow_id == WorkflowModel.id
                )
                .where(WorkflowRunModel.id == run_id)
            )
            return result.scalar_one_or_none()

    async def get_workflow_runs_by_workflow_id(
        self,
        workflow_id: int,
        user_id: int = None,
        organization_id: int = None,
        limit: int = 50,
        offset: int = 0,
        filters: Optional[List[Dict[str, Any]]] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = "desc",
    ) -> tuple[list[WorkflowRunResponseSchema], int]:
        async with tenant_read(self.async_session, organization_id) as session:
            # Build base query
            base_query = (
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(WorkflowRunModel.workflow_id == workflow_id)
            )

            if organization_id:
                # Filter by organization_id when provided
                base_query = base_query.where(
                    WorkflowModel.organization_id == organization_id
                )
            elif user_id:
                # Fallback to user_id for backwards compatibility
                base_query = base_query.where(WorkflowModel.user_id == user_id)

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
                    contains_eager(WorkflowRunModel.workflow).load_only(
                        WorkflowModel.organization_id
                    )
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
                        "annotations": {"embed": run.annotations["embed"]}
                        if isinstance((run.annotations or {}).get("embed"), dict)
                        and run.annotations["embed"].get("source") == "share_link"
                        else None,
                    }
                )
                for run in result.scalars().all()
            ]
            return runs, total_count

    async def update_workflow_run(
        self,
        run_id: int,
        is_completed: bool = False,
        recording_url: str | None = None,
        transcript_url: str | None = None,
        storage_backend: str | None = None,
        usage_info: dict | None = None,
        cost_info: dict | None = None,
        initial_context: dict | None = None,
        gathered_context: dict | None = None,
        logs: dict | None = None,
        state: str | None = None,
        annotations: dict | None = None,
        extra: dict | None = None,
        model_configuration_snapshot: dict | None = None,
        only_if_unfinished: bool = False,
        expected_state: str | None = None,
        expected_voice_deadline: datetime | None = None,
        expected_call_id: str | None = None,
        expected_config_id: int | None = None,
        expected_terminal_call: dict | None = None,
        campaign_retry: CampaignRetryPlan | None = None,
        preserve_run_history: bool = False,
        organization_id: int | None = None,
    ) -> WorkflowRunModel | None:
        """Merge supplied fields under a row lock.

        Pass only changed context keys, not a previously read context snapshot;
        incoming values take precedence over the current stored values.
        """
        async with self.async_session() as session:
            # Use SELECT FOR UPDATE to lock the row during the update
            query = select(WorkflowRunModel).where(WorkflowRunModel.id == run_id)
            if organization_id is not None:
                query = query.where(
                    WorkflowRunModel.workflow.has(
                        WorkflowModel.organization_id == organization_id
                    )
                )
            result = await session.execute(query.with_for_update())
            run = result.scalars().first()
            if not run:
                raise ValueError(f"Workflow run with ID {run_id} not found")
            if only_if_unfinished and run.is_completed:
                return None
            if expected_state is not None and run.state != expected_state:
                return None
            if expected_voice_deadline is not None and (
                run.voice_recovery_at != expected_voice_deadline
                or (run.logs or {}).get("terminal_call") != expected_terminal_call
                or run.is_completed
                or (
                    run.campaign_id is not None
                    and (run.logs or {}).get("provider_terminated") is not True
                )
                or (run.gathered_context or {}).get("call_id") != expected_call_id
                or (
                    expected_call_id is None
                    and run.mode != WorkflowRunMode.SMALLWEBRTC.value
                    and (run.logs or {}).get("provider_terminated") is not True
                    and (
                        run.state != WorkflowRunState.INITIALIZED.value
                        or run.call_type != CallType.OUTBOUND.value
                    )
                )
                or (run.initial_context or {}).get("telephony_configuration_id")
                != expected_config_id
            ):
                return None
            if campaign_retry is not None:
                if (
                    not is_completed
                    or expected_voice_deadline is None
                    or run.campaign_id != campaign_retry.campaign_id
                    or run.queued_run_id != campaign_retry.queued_run_id
                    or organization_id is None
                ):
                    return None
                # The same transaction owns the validated recovery claim,
                # retry decision, terminal state and notification intent.
                await self.record_campaign_retry_decision(
                    workflow_run_id=run.id,
                    campaign_id=run.campaign_id,
                    organization_id=organization_id,
                    reason=campaign_retry.reason,
                    scheduled_for=campaign_retry.scheduled_for,
                    transaction=session,
                )
            if model_configuration_snapshot:
                # Replaced wholesale: the pre-call fetch re-resolves the run's
                # whole setup, so a merge would mix two credential selections.
                run.model_configuration_snapshot = model_configuration_snapshot
            if recording_url:
                run.recording_url = recording_url
            if transcript_url:
                run.transcript_url = transcript_url
            if storage_backend:
                run.storage_backend = storage_backend
            if usage_info:
                run.usage_info = (
                    {**usage_info, **(run.usage_info or {})}
                    if preserve_run_history
                    else usage_info
                )
            if cost_info:
                run.cost_info = cost_info
            if initial_context:
                # Merge initial context patches so independent call-start/runtime
                # writers do not erase keys stored earlier in the run lifecycle.
                run.initial_context = {
                    **(run.initial_context or {}),
                    **initial_context,
                }
            if gathered_context:
                # A request-only status may race the first real CallUUID.
                # Never downgrade an established call to its provisional UUID.
                if (
                    run.mode in {"plivo", "vobiz"}
                    and run.gathered_context.get("call_id")
                    and gathered_context.get("call_id")
                    and gathered_context["call_id"]
                    == run.gathered_context.get(f"{run.mode}_request_uuid")
                ):
                    gathered_context = {
                        k: v for k, v in gathered_context.items() if k != "call_id"
                    }
                # Lets merge the incoming gathered context keys with the existing ones
                merged = {
                    **run.gathered_context,
                    **gathered_context,
                }
                # `call_tags` is a list, so the key merge above replaces it
                # wholesale. Two writers each hold their own snapshot of a
                # finishing run -- the engine's `_gathered_context` and the copy
                # `on_pipeline_finished` takes via `get_gathered_context` -- and
                # whichever lands second was dropping the other's tags. Union
                # them so a call keeps both its disposition and `user_speech`.
                tags = append_unique_tags(
                    run.gathered_context.get("call_tags"),
                    gathered_context.get("call_tags"),
                )
                if tags:
                    merged["call_tags"] = tags
                run.gathered_context = merged
            if logs:
                # Lets merge the incoming logs key with existing ones
                if preserve_run_history and "realtime_feedback_events" in logs:
                    logs = {
                        **logs,
                        "realtime_feedback_events": [
                            *((run.logs or {}).get("realtime_feedback_events") or []),
                            *logs["realtime_feedback_events"],
                        ],
                    }
                run.logs = {**run.logs, **logs}
                if (
                    logs.get("provider_terminated") is True
                    and not run.is_completed
                    and (
                        run.campaign_id is not None
                        or run.state == WorkflowRunState.RUNNING.value
                    )
                    and run.voice_recovery_at is None
                ):
                    # Arm once under the log write's row lock. Repeated hangups
                    # must not postpone recovery or disturb a live heartbeat.
                    run.voice_recovery_at = datetime.now(UTC) + VOICE_RECOVERY_GRACE
            if annotations:
                run.annotations = {**run.annotations, **annotations}
            if extra:
                run.extra = merge_run_extra(run.extra, extra)
            if is_completed:
                run.is_completed = is_completed
            if state:
                run.state = state
            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(run)
        return run

    async def get_workflow_run_with_context(
        self, workflow_run_id: int
    ) -> Tuple[Optional[WorkflowRunModel], Optional[int]]:
        """
        Get workflow run with all related data and return organization_id.

        Returns:
            Tuple of (workflow_run, organization_id) or (None, None) if not found
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel)
                .options(
                    selectinload(WorkflowRunModel.definition),
                    selectinload(WorkflowRunModel.workflow).options(
                        selectinload(WorkflowModel.user),
                        selectinload(WorkflowModel.current_definition),
                    ),
                )
                .where(WorkflowRunModel.id == workflow_run_id)
            )
            workflow_run = result.scalars().first()

            if not workflow_run:
                return None, None

            if not workflow_run.workflow:
                return workflow_run, None

            organization_id = workflow_run.workflow.organization_id
            return workflow_run, organization_id

    async def ensure_public_access_token(self, workflow_run_id: int) -> Optional[str]:
        """Generate a public access token if not exists, return existing if present (idempotent).

        Args:
            workflow_run_id: The ID of the workflow run

        Returns:
            The public access token string, or None if workflow run not found
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel).where(WorkflowRunModel.id == workflow_run_id)
            )
            run = result.scalars().first()
            if not run:
                return None

            # Return existing token if present
            if run.public_access_token:
                return run.public_access_token

            # Generate and persist new token
            token = str(uuid.uuid4())
            run.public_access_token = token

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(run)

            return run.public_access_token

    async def get_workflow_run_by_public_token(
        self, token: str
    ) -> Optional[WorkflowRunModel]:
        """Lookup workflow run by public access token.

        Args:
            token: The public access token

        Returns:
            The WorkflowRunModel if found, None otherwise
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .options(
                    contains_eager(WorkflowRunModel.workflow).load_only(
                        WorkflowModel.organization_id
                    )
                )
                .where(
                    WorkflowRunModel.public_access_token == token,
                    WorkflowModel.organization_id.in_(OrganizationModel.active_ids()),
                )
            )
            return result.scalars().first()

    @staticmethod
    async def _lock_outbound_start(
        session,
        run_id,
        organization_id,
        provider,
        config_id,
        *,
        allow_unconfigured=False,
    ):
        """Only the owning configuration may claim an unbound, unstarted run."""
        run = await session.scalar(
            select(WorkflowRunModel)
            .join(WorkflowRunModel.workflow)
            .where(
                WorkflowRunModel.id == run_id,
                WorkflowModel.organization_id == organization_id,
                WorkflowRunModel.mode == provider,
                WorkflowRunModel.call_type == CallType.OUTBOUND.value,
                WorkflowRunModel.is_completed.is_(False),
                WorkflowRunModel.state == WorkflowRunState.INITIALIZED.value,
            )
            .with_for_update(of=WorkflowRunModel)
        )
        if not run or not config_id or (run.gathered_context or {}).get("call_id"):
            return None
        initial = run.initial_context or {}
        if (
            initial.get("provider", provider) != provider
            or initial.get("direction", "outbound") != "outbound"
        ):
            return None
        current = initial.get("telephony_configuration_id")
        if current != config_id and not (allow_unconfigured and current is None):
            return None
        return run

    async def reserve_outbound_attempt(
        self,
        run_id: int,
        *,
        organization_id: int,
        provider: str,
        config_id: int,
        attempt_digest: str,
        called_number: str,
    ) -> bool:
        """Attach a single attempt to a caller-supplied run before dispatch."""
        async with self.async_session() as session:
            run = await self._lock_outbound_start(
                session,
                run_id,
                organization_id,
                provider,
                config_id,
                allow_unconfigured=True,
            )
            if (
                not run
                or run.campaign_id is not None
                or (run.extra or {}).get("outbound_attempt_digest")
                or (run.gathered_context or {}).get("call_initiation_uncertain")
            ):
                return False
            run.extra = {**(run.extra or {}), "outbound_attempt_digest": attempt_digest}
            run.initial_context = {
                **(run.initial_context or {}),
                "telephony_configuration_id": config_id,
                "called_number": called_number,
                "direction": "outbound",
                "provider": provider,
            }
            run.voice_recovery_at = datetime.now(UTC) + VOICE_RECOVERY_GRACE
            await session.commit()
            return True

    async def record_uncertain_outbound_call(
        self,
        run_id: int,
        *,
        organization_id: int,
        provider: str,
        config_id: int,
        attempt_digest: str,
        error: str,
        started_at: datetime,
        deadline: datetime,
    ) -> bool:
        """A lost response cannot overwrite media or a confirmed call."""
        async with self.async_session() as session:
            run = await self._lock_outbound_start(
                session, run_id, organization_id, provider, config_id
            )
            if (
                not run
                or run.campaign_id is not None
                or (run.extra or {}).get("outbound_attempt_digest") != attempt_digest
            ):
                return False
            run.gathered_context = {
                **(run.gathered_context or {}),
                "call_initiation_uncertain": True,
                "error": error,
            }
            run.logs = {
                **(run.logs or {}),
                "outbound_uncertain_at": started_at.isoformat(),
            }
            run.voice_recovery_at = deadline
            await session.commit()
            return True

    async def bind_verified_outbound_call(
        self,
        run_id: int,
        *,
        organization_id: int,
        provider: str,
        config_id: int,
        attempt_id: str,
        call_id: str,
        expected_destination: str | None = None,
    ) -> bool:
        """Bind a verified carrier record exactly once, including for campaigns."""
        if not isinstance(call_id, str) or not call_id:
            return False
        async with self.async_session() as session:
            run = await self._lock_outbound_start(
                session, run_id, organization_id, provider, config_id
            )
            if not run or not matches_outbound_attempt(run, attempt_id):
                return False
            if (
                expected_destination is not None
                and (run.initial_context or {}).get("called_number")
                != expected_destination
            ):
                return False
            context = dict(run.gathered_context or {})
            if not context.get("call_initiation_uncertain"):
                return False
            context.pop("call_recovery_token", None)
            context.pop("call_initiation_uncertain", None)
            context["call_id"] = call_id
            run.gathered_context = context
            if run.campaign_id is None:
                # Invalidate any in-flight startup timeout and let the
                # callback persist the carrier's disposition first.
                run.voice_recovery_at = datetime.now(UTC) + VOICE_RECOVERY_GRACE
            await session.commit()
            return True

    async def get_billing_run_links(
        self, organization_id: int, run_ids: set[int], plivo_call_ids: set[str]
    ) -> list[tuple[int, int, str | None]]:
        """Resolve one ledger page within the organization, including older Plivo charges."""
        if not run_ids and not plivo_call_ids:
            return []
        call_id = _CARRIER_CALL_ID
        match = WorkflowRunModel.id.in_(run_ids)
        if plivo_call_ids:
            match = or_(
                match,
                (WorkflowRunModel.mode == WorkflowRunMode.PLIVO.value)
                & call_id.in_(plivo_call_ids),
            )
        async with self.async_session() as session:
            result = await session.execute(
                select(
                    WorkflowRunModel.id,
                    WorkflowRunModel.workflow_id,
                    call_id,
                    WorkflowRunModel.mode,
                )
                .join(WorkflowRunModel.workflow)
                .where(WorkflowModel.organization_id == organization_id, match)
            )
            return [
                (rid, wid, cid if mode == WorkflowRunMode.PLIVO.value else None)
                for rid, wid, cid, mode in result
            ]

    async def telephony_call_exists(
        self, provider: str, call_id: str, *, organization_id: int | None = None
    ) -> bool:
        """Deduplicate even ambiguous call IDs without returning a foreign run."""
        if not isinstance(call_id, str) or not call_id:
            return True
        query = select(WorkflowRunModel.id).where(
            WorkflowRunModel.mode == provider,
            _CARRIER_CALL_ID == call_id,
        )
        if organization_id is not None:
            query = query.join(WorkflowRunModel.workflow).where(
                WorkflowModel.organization_id == organization_id
            )
        async with self.async_session() as session:
            return await session.scalar(query.limit(1)) is not None

    async def promote_telephony_call(
        self,
        *,
        run_id: int,
        organization_id: int,
        provider: str,
        request_id: str,
        call_id: str,
        legacy_plivo_config_id: int | None = None,
    ) -> bool:
        """Replace the provisional request UUID exactly once, under the run lock."""
        if provider not in {"vobiz", "plivo"} or not request_id or not call_id:
            return False
        async with self.async_session() as session:
            run = await session.scalar(
                select(WorkflowRunModel)
                .where(
                    WorkflowRunModel.id == run_id,
                    WorkflowRunModel.mode == provider,
                    WorkflowRunModel.workflow.has(
                        WorkflowModel.organization_id == organization_id
                    ),
                )
                .with_for_update()
            )
            if not run:
                return False
            context = run.gathered_context or {}
            if (
                legacy_plivo_config_id is not None
                and provider == "plivo"
                and "plivo_request_uuid" not in context
            ):
                # Recheck eligibility under the same lock as promotion. A new
                # dialer sets the field even when it gets a final UUID directly.
                initial = run.initial_context or {}
                if (
                    run.is_completed
                    or run.state != WorkflowRunState.INITIALIZED.value
                    or run.call_type != CallType.OUTBOUND.value
                    or initial.get("direction") != "outbound"
                    or initial.get("telephony_configuration_id")
                    != legacy_plivo_config_id
                    or context.get("provider") != "plivo"
                    or context.get("call_id") != request_id
                ):
                    return False
                context = {**context, "plivo_request_uuid": request_id}
            if context.get(f"{provider}_request_uuid") != request_id:
                return False
            if context.get("call_id") != request_id:
                return context.get("call_id") == call_id
            run.gathered_context = {**context, "call_id": call_id}
            await session.commit()
            return True

    async def get_telephony_webhook_run(
        self,
        provider: str,
        *,
        run_id: int | None = None,
        call_id: str | None = None,
        organization_id: int | None = None,
        workflow_id: int | None = None,
    ) -> WorkflowRunModel | None:
        """Resolve a callback within its provider before selecting a run.

        Call IDs can overlap across providers. Load the owning workflow so
        credentials always use its organization. Ambiguous IDs cannot authorize
        a callback even when both runs used the same provider.
        """
        if run_id is None and not call_id:
            return None
        if call_id is not None and (not isinstance(call_id, str) or not call_id):
            return None
        query = (
            select(WorkflowRunModel)
            .join(WorkflowRunModel.workflow)
            .options(contains_eager(WorkflowRunModel.workflow))
            .where(
                WorkflowRunModel.mode == provider,
                WorkflowModel.organization_id.in_(OrganizationModel.active_ids()),
            )
        )
        if run_id is not None:
            query = query.where(WorkflowRunModel.id == run_id)
        if call_id is not None:
            query = query.where(_CARRIER_CALL_ID == call_id)
        if workflow_id is not None:
            query = query.where(WorkflowRunModel.workflow_id == workflow_id)
        if organization_id is not None:
            query = query.where(WorkflowModel.organization_id == organization_id)
        async with self.async_session() as session:
            matches = (await session.scalars(query.limit(2))).all()
            return matches[0] if len(matches) == 1 else None

    async def list_voice_runs_for_workflow(
        self,
        workflow_id: int,
        organization_id: int,
        limit: int = 10,
        min_duration_seconds: float = 30.0,
        disposition_filter: Optional[str] = None,
        failed_only: bool = False,
        since: Optional[datetime] = None,
        call_type: Optional[str] = None,
    ) -> List[dict]:
        """Return completed voice runs for a workflow, scoped to an org.

        Restricts to actual voice transports (excludes the text-chat modes)
        and incomplete runs. Results are ordered newest-first.

        When ``min_duration_seconds > 0``, runs whose ``usage_info`` has no
        ``call_duration_seconds`` are also excluded (an unknown duration
        cannot be confirmed to meet the threshold). Pass 0 to include every
        completed voice run regardless of recorded duration, including the
        zero-duration runs a rejected call leaves behind.

        ``failed_only`` keeps runs that were rejected before starting or that
        ended on an error (see ``FAILED_CALL_STATUSES``). ``since`` keeps runs
        created at or after that instant, and ``call_type`` is "inbound" or
        "outbound".

        Returns dicts with: id (the run PK, also the Axiom `extra.run_id`
        correlator), call_type, duration_seconds, disposition, created_at,
        transcript_url, storage_backend, agent_version (the version number of
        the definition the run was bound to), and the recorded failure facts
        call_status, call_disposition, recorded_error, telephony_error_code,
        telephony_sip_code and pipeline_errors.
        """
        async with self.async_session() as session:
            query = (
                select(WorkflowRunModel, WorkflowDefinitionModel.version_number)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .outerjoin(
                    WorkflowDefinitionModel,
                    WorkflowRunModel.definition_id == WorkflowDefinitionModel.id,
                )
                .where(
                    *_voice_run_filters(
                        workflow_id,
                        organization_id,
                        min_duration_seconds=min_duration_seconds,
                        disposition_filter=disposition_filter,
                        failed_only=failed_only,
                        since=since,
                        call_type=call_type,
                    )
                )
            )

            result = await session.execute(
                query.order_by(
                    WorkflowRunModel.created_at.desc(), WorkflowRunModel.id.desc()
                ).limit(limit)
            )

            runs = []
            for run, version_number in result.all():
                gathered_context = run.gathered_context or {}
                runs.append(
                    {
                        "id": run.id,
                        "call_type": run.call_type,
                        "duration_seconds": (run.usage_info or {}).get(
                            "call_duration_seconds"
                        ),
                        "disposition": gathered_context.get("mapped_call_disposition"),
                        "created_at": (
                            run.created_at.isoformat() if run.created_at else None
                        ),
                        "transcript_url": run.transcript_url,
                        "storage_backend": run.storage_backend,
                        "agent_version": version_number,
                        "call_status": gathered_context.get("call_status"),
                        "call_disposition": gathered_context.get("call_disposition"),
                        "recorded_error": gathered_context.get("error"),
                        "telephony_error_code": gathered_context.get(
                            "telephony_error_code"
                        ),
                        "telephony_sip_code": gathered_context.get(
                            "telephony_sip_code"
                        ),
                        "pipeline_errors": _pipeline_errors(
                            (run.logs or {}).get("realtime_feedback_events")
                        ),
                    }
                )
            return runs

    async def get_voice_run_outcomes_for_workflow(
        self,
        workflow_id: int,
        organization_id: int,
        since: Optional[datetime] = None,
        limit: int = MAX_CALL_STATS_ROWS,
    ) -> dict:
        """Per-call outcome facts for a workflow's completed voice runs.

        Feeds call statistics, so it reads only the handful of values an
        aggregate needs instead of whole run rows: the event log of a long call
        is large, and only failed runs have theirs loaded (for the pipeline
        error that ended them).

        Returns ``{"total": <matching runs>, "rows": [...]}`` with the newest
        ``limit`` runs. Each row has: id, call_type, duration_seconds,
        disposition, call_disposition, call_status, recorded_error,
        telephony_error_code, telephony_sip_code, end_node (the node the last
        logged event was stamped with), last_new_node (the last entry of
        ``nodes_visited``) and pipeline_errors.
        """
        filters = _voice_run_filters(workflow_id, organization_id, since=since)
        context = WorkflowRunModel.gathered_context
        events = WorkflowRunModel.logs.op("->")("realtime_feedback_events")
        async with self.async_session() as session:
            total = await session.scalar(
                select(func.count(WorkflowRunModel.id))
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(*filters)
            )
            result = await session.execute(
                select(
                    WorkflowRunModel.id,
                    WorkflowRunModel.call_type,
                    _json_text(WorkflowRunModel.usage_info, "call_duration_seconds"),
                    _json_text(context, "mapped_call_disposition"),
                    _json_text(context, "call_disposition"),
                    _json_text(context, "call_status"),
                    _json_text(context, "error"),
                    _json_text(context, "telephony_error_code"),
                    _json_text(context, "telephony_sip_code"),
                    _json_text(events, -1, "node_name"),
                    _json_text(context, "nodes_visited", -1),
                    case((_failed_run_condition(), events), else_=None),
                )
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(*filters)
                .order_by(
                    WorkflowRunModel.created_at.desc(), WorkflowRunModel.id.desc()
                )
                .limit(limit)
            )
            rows = [
                {
                    "id": run_id,
                    "call_type": call_type,
                    "duration_seconds": _duration_value(duration),
                    "disposition": disposition,
                    "call_disposition": call_disposition,
                    "call_status": call_status,
                    "recorded_error": recorded_error,
                    "telephony_error_code": telephony_error_code,
                    "telephony_sip_code": telephony_sip_code,
                    "end_node": end_node,
                    "last_new_node": last_new_node,
                    "pipeline_errors": _pipeline_errors(failed_events),
                }
                for (
                    run_id,
                    call_type,
                    duration,
                    disposition,
                    call_disposition,
                    call_status,
                    recorded_error,
                    telephony_error_code,
                    telephony_sip_code,
                    end_node,
                    last_new_node,
                    failed_events,
                ) in result.all()
            ]
            return {"total": total or 0, "rows": rows}
