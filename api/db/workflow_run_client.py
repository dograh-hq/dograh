import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import Float, cast, func
from sqlalchemy.future import select
from sqlalchemy.orm import joinedload, selectinload

from api.db.base_client import BaseDBClient
from api.db.filters import apply_workflow_run_filters, get_workflow_run_order_clause
from api.db.models import (
    OrganizationModel,
    UserModel,
    WorkflowDefinitionModel,
    WorkflowModel,
    WorkflowRunModel,
)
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


class WorkflowRunClient(BaseDBClient):
    async def create_workflow_run(
        self,
        name: str,
        workflow_id: int,
        mode: str,
        user_id: int,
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
    ) -> WorkflowRunModel:
        """Create a run."""
        async with self.async_session() as session:
            workflow_query = (
                select(WorkflowModel)
                .options(joinedload(WorkflowModel.user))
                .where(WorkflowModel.id == workflow_id)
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

            new_run = WorkflowRunModel(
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
                        {"campaign_traffic_split": campaign_traffic_split}
                        if campaign_traffic_split
                        else {}
                    ),
                },
            )
            session.add(new_run)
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
            if run is None or run.state != WorkflowRunState.INITIALIZED.value:
                return False
            run.state = WorkflowRunState.RUNNING.value
            await session.commit()
            return True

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
                .join(UserModel, WorkflowModel.user_id == UserModel.id)
                .outerjoin(
                    OrganizationModel,
                    UserModel.selected_organization_id == OrganizationModel.id,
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
                    joinedload(WorkflowRunModel.workflow).joinedload(
                        WorkflowModel.user
                    ),
                    joinedload(WorkflowRunModel.workflow)
                    .joinedload(WorkflowModel.user)
                    .joinedload(UserModel.selected_organization),
                )
                .order_by(order_clause, WorkflowRunModel.id.desc())
                .limit(limit)
                .offset(offset)
            )
            workflow_runs = result.scalars().all()

            # Format the response
            formatted_runs = []
            for run in workflow_runs:
                organization = (
                    run.workflow.user.selected_organization
                    if run.workflow.user
                    else None
                )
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
        async with self.async_session() as session:
            query = (
                select(WorkflowRunModel)
                .options(selectinload(WorkflowRunModel.definition))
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
        async with self.async_session() as session:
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
                base_query.order_by(order_clause, WorkflowRunModel.id.desc())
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
        expected_recovery_token: str | None = None,
    ) -> WorkflowRunModel | None:
        """Merge supplied fields under a row lock.

        Pass only changed context keys, not a previously read context snapshot;
        incoming values take precedence over the current stored values.
        """
        async with self.async_session() as session:
            # Use SELECT FOR UPDATE to lock the row during the update
            result = await session.execute(
                select(WorkflowRunModel)
                .where(WorkflowRunModel.id == run_id)
                .with_for_update()
            )
            run = result.scalars().first()
            if not run:
                raise ValueError(f"Workflow run with ID {run_id} not found")
            if only_if_unfinished and run.is_completed:
                return None
            if expected_recovery_token is not None and (
                run.state != WorkflowRunState.INITIALIZED.value
                or (run.gathered_context or {}).get("call_recovery_token")
                != expected_recovery_token
                or (run.gathered_context or {}).get("call_id")
            ):
                return None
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
                run.usage_info = usage_info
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
                run.logs = {**run.logs, **logs}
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
                select(WorkflowRunModel).where(
                    WorkflowRunModel.public_access_token == token
                )
            )
            return result.scalars().first()

    async def list_stale_uncertain_outbound_calls(self, cutoff: datetime):
        token = WorkflowRunModel.gathered_context["call_recovery_token"].as_string()
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowRunModel.id, token)
                .where(
                    WorkflowRunModel.campaign_id.is_(None),
                    WorkflowRunModel.mode == WorkflowRunMode.DIAL.value,
                    WorkflowRunModel.state == WorkflowRunState.INITIALIZED.value,
                    WorkflowRunModel.is_completed.is_(False),
                    WorkflowRunModel.logs["outbound_uncertain_at"].as_string()
                    <= cutoff.isoformat(),
                    token.is_not(None),
                )
                .order_by(WorkflowRunModel.id)
                .limit(100)
            )
            return result.all()

    async def bind_uncertain_dial_call(
        self,
        run_id: int,
        organization_id: int,
        config_id: int,
        token: str,
        call_id: str,
    ) -> bool:
        """Claim an uncertain placement only for the original outbound attempt."""
        if not token:
            return False
        async with self.async_session() as session:
            run = (
                await session.execute(
                    select(WorkflowRunModel)
                    .join(WorkflowRunModel.workflow)
                    .where(
                        WorkflowRunModel.id == run_id,
                        WorkflowModel.organization_id == organization_id,
                        WorkflowRunModel.mode == WorkflowRunMode.DIAL.value,
                        WorkflowRunModel.call_type == CallType.OUTBOUND.value,
                        WorkflowRunModel.is_completed.is_(False),
                    )
                    .with_for_update(of=WorkflowRunModel)
                )
            ).scalar_one_or_none()
            if (
                not run
                or (run.initial_context or {}).get("telephony_configuration_id")
                != config_id
            ):
                return False
            context = dict(run.gathered_context or {})
            if (
                context.get("call_recovery_token") != token
                or not context.get("call_initiation_uncertain")
                or context.get("call_id")
            ):
                return False
            context.pop("call_recovery_token")
            context["call_id"] = call_id
            run.gathered_context = context
            await session.commit()
            return True

    async def get_workflow_run_by_call_id(
        self, call_id: str
    ) -> Optional[WorkflowRunModel]:
        """Find workflow run by call_id stored in gathered_context.

        Args:
            call_id: The telephony call ID to search for

        Returns:
            The WorkflowRunModel if found, None otherwise
        """
        async with self.async_session() as session:
            # Use JSON text extraction to find matching call_id
            # This leverages the idx_workflow_runs_call_id index
            result = await session.execute(
                select(WorkflowRunModel)
                .options(
                    joinedload(WorkflowRunModel.workflow).joinedload(WorkflowModel.user)
                )
                .where(
                    WorkflowRunModel.gathered_context.op("->>")("call_id") == call_id
                )
                .order_by(WorkflowRunModel.created_at.desc())
                .limit(1)
            )
            return result.scalars().first()

    async def list_voice_runs_for_workflow(
        self,
        workflow_id: int,
        organization_id: int,
        limit: int = 10,
        min_duration_seconds: float = 30.0,
        disposition_filter: Optional[str] = None,
    ) -> List[dict]:
        """Return completed voice runs for a workflow, scoped to an org.

        Restricts to actual voice transports (excludes the text-chat modes)
        and incomplete runs. Results are ordered newest-first.

        When ``min_duration_seconds > 0``, runs whose ``usage_info`` has no
        ``call_duration_seconds`` are also excluded (an unknown duration
        cannot be confirmed to meet the threshold). Pass 0 to include every
        completed voice run regardless of recorded duration.

        Returns dicts with: id (the run PK, also the Axiom `extra.run_id`
        correlator), call_type, duration_seconds, disposition, created_at,
        transcript_url, storage_backend.
        """
        # Allowlist of real voice modes, derived from the enum so new
        # transports are picked up automatically. A denylist misses the
        # historical uppercase "CHAT" value (WorkflowRunMode.CHAT).
        voice_modes = [
            m.value
            for m in WorkflowRunMode
            if m not in (WorkflowRunMode.TEXTCHAT, WorkflowRunMode.CHAT)
        ]
        async with self.async_session() as session:
            query = (
                select(WorkflowRunModel)
                .join(WorkflowModel, WorkflowRunModel.workflow_id == WorkflowModel.id)
                .where(
                    WorkflowRunModel.workflow_id == workflow_id,
                    WorkflowModel.organization_id == organization_id,
                    WorkflowRunModel.is_completed == True,
                    WorkflowRunModel.mode.in_(voice_modes),
                )
            )

            if min_duration_seconds > 0:
                query = query.where(
                    cast(
                        WorkflowRunModel.usage_info.op("->>")("call_duration_seconds"),
                        Float,
                    )
                    >= min_duration_seconds
                )

            if disposition_filter:
                query = query.where(
                    WorkflowRunModel.gathered_context.op("->>")(
                        "mapped_call_disposition"
                    )
                    == disposition_filter
                )

            result = await session.execute(
                query.order_by(WorkflowRunModel.created_at.desc()).limit(limit)
            )
            rows = result.scalars().all()

            return [
                {
                    "id": run.id,
                    "call_type": run.call_type,
                    "duration_seconds": (run.usage_info or {}).get(
                        "call_duration_seconds"
                    ),
                    "disposition": (run.gathered_context or {}).get(
                        "mapped_call_disposition"
                    ),
                    "created_at": (
                        run.created_at.isoformat() if run.created_at else None
                    ),
                    "transcript_url": run.transcript_url,
                    "storage_backend": run.storage_backend,
                }
                for run in rows
            ]
