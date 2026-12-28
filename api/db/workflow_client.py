from datetime import UTC, datetime
from typing import Optional

from loguru import logger
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.future import select
from sqlalchemy.orm import load_only, selectinload

from api.db.base_client import BaseDBClient
from api.db.inline_models import BINDING, inline_workflow_settings
from api.db.model_connection_client import ModelCatalogNotFound, ModelConnectionClient
from api.db.models import (
    BuilderConversationModel,
    NamedModelConfigurationModel,
    OrganizationModel,
    ProviderConnectionModel,
    WorkflowDefinitionModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.db.tenant_session import tenant_read
from api.schemas.model_connections import has_unresolved_legacy_settings
from api.utils.workflow_revision import (
    DraftChangedError,
    draft_revision,
    workflow_revision,
)


class WorkflowClient(BaseDBClient):
    async def create_builder_workflow(
        self,
        *,
        workflow_uuid: str,
        name: str,
        workflow_definition: dict,
        user_id: int,
        organization_id: int,
        builder_session_id: str | None = None,
    ) -> WorkflowModel:
        """Atomically create a workflow with V1 published; workflow_uuid is the retry key.

        V1 is published like ``create_workflow`` so the agent is callable from
        every entry point that runs the released version (embed, inbound
        numbers, API triggers), not only from editor test calls. Later builder
        saves go to a draft via ``save_workflow_draft``.
        """
        async with self.async_session() as session:

            async def existing():
                return await session.scalar(
                    select(WorkflowModel).where(
                        WorkflowModel.workflow_uuid == workflow_uuid,
                        WorkflowModel.organization_id == organization_id,
                        WorkflowModel.user_id == user_id,
                    )
                )

            if workflow := await existing():
                if workflow.workflow_definition != workflow_definition:
                    raise ValueError(
                        "This conversation already created a different agent. Continue in the agent editor or start a new conversation."
                    )
                return workflow
            initial = await self._initial_model_settings(session, organization_id)
            workflow = WorkflowModel(
                workflow_configurations=initial,
                workflow_uuid=workflow_uuid,
                name=name,
                user_id=user_id,
                organization_id=organization_id,
                workflow_definition=workflow_definition,
                created_via="builder",
            )
            try:
                session.add(workflow)
                await session.flush()
                definition = WorkflowDefinitionModel(
                    workflow_id=workflow.id,
                    workflow_json=workflow_definition,
                    status="published",
                    version_number=1,
                    is_current=True,
                    published_at=datetime.now(UTC),
                    workflow_configurations=initial,
                    template_context_variables={},
                    extra_metadata={
                        "builder_sessions": {str(user_id): builder_session_id}
                    }
                    if builder_session_id
                    else {},
                )
                session.add(definition)
                await session.flush()
                workflow.released_definition_id = definition.id
                await session.commit()
                await session.refresh(workflow)
                return workflow
            except IntegrityError:
                await session.rollback()
                if workflow := await existing():
                    if workflow.workflow_definition != workflow_definition:
                        raise ValueError(
                            "This conversation already created a different agent. Continue in the agent editor or start a new conversation."
                        )
                    return workflow
                raise

    async def get_workflow_origin(
        self, workflow_id: int, *, organization_id: int
    ) -> tuple[str, bool]:
        """Return ``(created_via, builder_edited)`` for a workflow.

        Reads the stamped ``workflows.created_via`` column and whether the
        builder has worked on the agent: the anchor (first) definition carries a
        ``builder_sessions`` link, or a builder conversation about it was used.
        Missing workflow resolves to ``("unknown", False)``.
        """
        from api.utils.workflow_origin import resolve_workflow_origin

        async with self.async_session() as session:
            row = (
                await session.execute(
                    select(
                        WorkflowModel.created_via,
                        WorkflowDefinitionModel.extra_metadata,
                    )
                    .join(
                        WorkflowDefinitionModel,
                        WorkflowModel.id == WorkflowDefinitionModel.workflow_id,
                    )
                    .where(
                        WorkflowModel.id == workflow_id,
                        WorkflowModel.organization_id == organization_id,
                    )
                    .order_by(WorkflowDefinitionModel.id)
                    .limit(1)
                )
            ).first()
            if row is None:
                return resolve_workflow_origin(None, False)
            created_via, extra_metadata = row
            # The builder touched this agent if it created it (the link
            # written at creation) or any conversation about it was used.
            has_builder_session = bool(
                (extra_metadata or {}).get("builder_sessions")
            ) or bool(
                await session.scalar(
                    select(BuilderConversationModel.id)
                    .where(
                        BuilderConversationModel.workflow_id == workflow_id,
                        BuilderConversationModel.organization_id == organization_id,
                        (BuilderConversationModel.title != "")
                        | (BuilderConversationModel.harness_version == 1),
                    )
                    .limit(1)
                )
            )
            return resolve_workflow_origin(created_via, has_builder_session)

    async def _lock_workflow_model_catalog(self, session, workflow_id):
        """Serialize catalog references with archive and normalization writes."""
        row = (
            await session.execute(
                select(WorkflowModel.id, WorkflowModel.organization_id).where(
                    WorkflowModel.id == workflow_id
                )
            )
        ).first()
        if row is None:
            raise ValueError(f"Workflow with ID {workflow_id} not found")
        if row.organization_id is not None:
            await ModelConnectionClient._lock_catalog(
                self, session, row.organization_id
            )
        return row.organization_id

    async def _check_workflow_model_references(
        self, session, organization_id, configurations
    ):
        override = (configurations or {}).get("model_configuration_override")
        if not override:
            return
        if organization_id is None:
            raise ModelCatalogNotFound("Organization not found")
        selected = [override]
        if override.get("model_configuration_uuid"):
            configuration = await ModelConnectionClient._catalog_row(
                self,
                session,
                NamedModelConfigurationModel,
                organization_id,
                override["model_configuration_uuid"],
            )
            if configuration is None:
                raise ModelCatalogNotFound("Model configuration not found")
            selected.append(configuration.configuration)
        for configuration in selected:
            selections = [
                configuration.get(role)
                for role in ("llm", "stt", "tts", "realtime", "embeddings")
            ]
            selections.extend(
                rule["target"]
                for rule in (configuration.get("llm_fallback") or {}).get("rules", [])
            )
            for selection in selections:
                if not selection or "provider_connection_uuid" not in selection:
                    continue
                connection = await ModelConnectionClient._catalog_row(
                    self,
                    session,
                    ProviderConnectionModel,
                    organization_id,
                    selection["provider_connection_uuid"],
                )
                if connection is None:
                    raise ModelCatalogNotFound("Provider connection not found")

    async def get_workflow_definition(
        self, workflow_id: int, definition_id: int, organization_id: int
    ) -> WorkflowDefinitionModel | None:
        async with self.async_session() as session:
            return await session.scalar(
                select(WorkflowDefinitionModel)
                .join(
                    WorkflowModel,
                    WorkflowModel.id == WorkflowDefinitionModel.workflow_id,
                )
                .where(
                    WorkflowDefinitionModel.id == definition_id,
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowModel.organization_id == organization_id,
                )
            )

    async def get_workflow_version_summaries(
        self, workflow_id: int, organization_id: int
    ):
        async with self.async_session() as session:
            result = await session.execute(
                select(
                    WorkflowDefinitionModel.id,
                    WorkflowDefinitionModel.version_number,
                    WorkflowDefinitionModel.status,
                    WorkflowDefinitionModel.published_at,
                )
                .join(
                    WorkflowModel,
                    WorkflowModel.id == WorkflowDefinitionModel.workflow_id,
                )
                .where(
                    WorkflowModel.id == workflow_id,
                    WorkflowModel.organization_id == organization_id,
                    WorkflowDefinitionModel.status.in_(["published", "archived"]),
                )
                .order_by(WorkflowDefinitionModel.version_number.desc())
            )
            return [dict(row) for row in result.mappings()]

    async def _next_version_number(self, session, workflow_id: int) -> int:
        """Get the next version number for a workflow."""
        result = await session.execute(
            select(func.max(WorkflowDefinitionModel.version_number)).where(
                WorkflowDefinitionModel.workflow_id == workflow_id,
            )
        )
        current_max = result.scalar()
        return (current_max or 0) + 1

    async def _initial_model_settings(self, session, organization_id, override=None):
        if organization_id is None:
            return {}
        await ModelConnectionClient._lock_catalog(self, session, organization_id)
        settings = await inline_workflow_settings(
            session, organization_id, {BINDING: override} if override else {}
        )
        await self._check_workflow_model_references(session, organization_id, settings)
        return settings

    async def create_workflow(
        self,
        name: str,
        workflow_definition: dict,
        user_id: int,
        organization_id: int = None,
        *,
        created_via: str = "blank",
        initial_model_override: dict | None = None,
    ) -> WorkflowModel:
        async with self.async_session() as session:
            try:
                initial = await self._initial_model_settings(
                    session, organization_id, initial_model_override
                )
                new_workflow = WorkflowModel(
                    workflow_configurations=initial,
                    name=name,
                    workflow_definition=workflow_definition,  # Keep for backwards compatibility
                    user_id=user_id,
                    organization_id=organization_id,
                    created_via=created_via,
                )
                session.add(new_workflow)
                await session.flush()  # Flush to get the workflow ID

                # Create the first definition as V1 published
                definition = WorkflowDefinitionModel(
                    workflow_json=workflow_definition,
                    workflow_id=new_workflow.id,
                    is_current=True,
                    status="published",
                    version_number=1,
                    published_at=datetime.now(UTC),
                    workflow_configurations=new_workflow.workflow_configurations or {},
                    template_context_variables=new_workflow.template_context_variables
                    or {},
                )
                session.add(definition)
                await session.flush()

                # Set the released pointer
                new_workflow.released_definition_id = definition.id

                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(new_workflow)
        return new_workflow

    # ------------------------------------------------------------------
    # Versioning methods
    # ------------------------------------------------------------------

    async def update_workflow_version_metadata(
        self,
        workflow_id: int,
        definition_id: int,
        organization_id: int,
        updates: dict[str, str | None],
    ) -> WorkflowDefinitionModel | None:
        """Update release notes while preserving the version's behavioral snapshot."""
        async with self.async_session() as session:
            version = await session.scalar(
                select(WorkflowDefinitionModel)
                .join(
                    WorkflowModel,
                    WorkflowModel.id == WorkflowDefinitionModel.workflow_id,
                )
                .where(
                    WorkflowDefinitionModel.id == definition_id,
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowModel.organization_id == organization_id,
                    WorkflowDefinitionModel.status.in_(["published", "archived"]),
                )
                .with_for_update(of=WorkflowDefinitionModel)
            )
            if version is None:
                return None

            metadata = dict(version.extra_metadata or {})
            for key in ("version_name", "change_description"):
                if key not in updates:
                    continue
                if updates[key] is None:
                    metadata.pop(key, None)
                else:
                    metadata[key] = updates[key]
            version.extra_metadata = metadata
            await session.commit()
            await session.refresh(version)
            return version

    async def save_workflow_draft(
        self,
        workflow_id: int,
        workflow_definition: dict | None = None,
        workflow_configurations: dict | None = None,
        template_context_variables: dict | None = None,
        expected_workflow_revision: str | None = None,
        workflow_name: str | None = None,
        expected_workflow_configurations: dict | None = None,
    ) -> WorkflowDefinitionModel:
        """Create or update a draft version for this workflow.

        If a draft already exists, it is updated in place.
        If no draft exists, a new one is created with the next version number.

        ``expected_workflow_configurations`` is the settings document the
        caller built its change from: the draft's, or the published version's
        when there is no draft. When those settings are no longer that
        document, the save is refused instead of overwriting whatever was
        saved, published or discarded in between.
        """
        async with self.async_session() as session:
            organization_id = await self._lock_workflow_model_catalog(
                session, workflow_id
            )
            if expected_workflow_revision is not None:
                workflow = await session.scalar(
                    select(WorkflowModel)
                    .where(WorkflowModel.id == workflow_id)
                    .with_for_update()
                )
                if (
                    workflow_revision(workflow.workflow_definition)
                    != expected_workflow_revision
                    and workflow.workflow_definition != workflow_definition
                ):
                    raise ValueError(
                        "The workflow changed since this proposal was built. "
                        "Ask the builder to apply your changes to the latest workflow."
                    )
            # Check for existing draft
            result = await session.execute(
                select(WorkflowDefinitionModel).where(
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowDefinitionModel.status == "draft",
                )
            )
            draft = result.scalars().first()
            published = None
            if draft is None:
                # Get current published to use as base for unspecified fields
                pub_result = await session.execute(
                    select(WorkflowDefinitionModel).where(
                        WorkflowDefinitionModel.workflow_id == workflow_id,
                        WorkflowDefinitionModel.status == "published",
                    )
                )
                published = pub_result.scalars().first()

            if expected_workflow_configurations is not None:
                # The settings a reader is given: the draft's, else the
                # published version's, else the workflow's own.
                current = (
                    draft or published or await session.get(WorkflowModel, workflow_id)
                )
                if (
                    current.workflow_configurations or {}
                ) != expected_workflow_configurations:
                    raise ValueError(
                        "The agent's settings changed since they were read. "
                        "Read them again and retry."
                    )

            # Older clients may omit this field when saving unrelated settings.
            # Never reset a previously independent agent to the workspace seed.
            if workflow_configurations is not None and not workflow_configurations.get(
                BINDING
            ):
                base = draft or published
                saved = (base.workflow_configurations or {}) if base else {}
                if has_unresolved_legacy_settings(saved):
                    raise ValueError(
                        "Choose model settings for this agent before saving."
                    )
                if BINDING in saved:
                    workflow_configurations = {
                        **workflow_configurations,
                        BINDING: saved[BINDING],
                    }

            if draft:
                # Update existing draft in place
                if workflow_definition is not None:
                    draft.workflow_json = workflow_definition
                if workflow_configurations is not None:
                    draft.workflow_configurations = workflow_configurations
                if template_context_variables is not None:
                    draft.template_context_variables = template_context_variables
            else:
                next_version = await self._next_version_number(session, workflow_id)

                draft = WorkflowDefinitionModel(
                    workflow_id=workflow_id,
                    workflow_json=workflow_definition
                    if workflow_definition is not None
                    else (published.workflow_json if published else {}),
                    workflow_configurations=workflow_configurations
                    if workflow_configurations is not None
                    else (published.workflow_configurations if published else {}),
                    template_context_variables=template_context_variables
                    if template_context_variables is not None
                    else (published.template_context_variables if published else {}),
                    status="draft",
                    version_number=next_version,
                    is_current=False,
                )
                session.add(draft)

            draft.workflow_configurations = await inline_workflow_settings(
                session, organization_id, draft.workflow_configurations or {}
            )
            await self._check_workflow_model_references(
                session, organization_id, draft.workflow_configurations
            )

            # Keep legacy columns on workflows table in sync with draft
            wf_result = await session.execute(
                select(WorkflowModel).where(WorkflowModel.id == workflow_id)
            )
            workflow = wf_result.scalars().first()
            if workflow:
                if workflow_name is not None:
                    workflow.name = workflow_name
                workflow.workflow_definition = draft.workflow_json
                workflow.workflow_configurations = draft.workflow_configurations
                workflow.template_context_variables = draft.template_context_variables

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(draft)
        return draft

    async def publish_workflow_draft(
        self,
        workflow_id: int,
        *,
        version_name: str | None = None,
        change_description: str | None = None,
        expected_draft_revision: str | None = None,
    ) -> WorkflowDefinitionModel:
        """Promote the current draft to published.

        - Draft → published
        - Previous published → archived
        - Updates released_definition_id on the workflow
        - Sets is_current for backward compatibility
        """
        async with self.async_session() as session:
            organization_id = await self._lock_workflow_model_catalog(
                session, workflow_id
            )
            # Check the reviewed snapshot under the same lock that promotes it.
            result = await session.execute(
                select(WorkflowDefinitionModel)
                .where(
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowDefinitionModel.status == "draft",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            draft = result.scalars().first()
            if expected_draft_revision is not None and (
                draft is None or draft_revision(draft) != expected_draft_revision
            ):
                raise DraftChangedError(
                    "This draft changed since you reviewed it. Reload the editor to review the latest changes."
                )
            if not draft:
                raise ValueError(f"No draft exists for workflow {workflow_id}")

            if has_unresolved_legacy_settings(draft.workflow_configurations or {}):
                raise ValueError(
                    "Choose model settings for this agent before publishing."
                )
            draft.workflow_configurations = await inline_workflow_settings(
                session, organization_id, draft.workflow_configurations or {}
            )
            await self._check_workflow_model_references(
                session, organization_id, draft.workflow_configurations
            )

            # Archive the current published version
            await session.execute(
                update(WorkflowDefinitionModel)
                .where(
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowDefinitionModel.status == "published",
                )
                .values(status="archived", is_current=False)
            )

            # Promote draft → published
            draft.status = "published"
            draft.published_at = datetime.now(UTC)
            draft.is_current = True
            metadata = dict(draft.extra_metadata or {})
            for key, value in {
                "version_name": version_name,
                "change_description": change_description,
            }.items():
                if value is None:
                    metadata.pop(key, None)
                else:
                    metadata[key] = value
            # Assign a new object so SQLAlchemy persists the JSON update.
            draft.extra_metadata = metadata

            # Update workflow's released pointer + legacy fields
            wf_result = await session.execute(
                select(WorkflowModel).where(WorkflowModel.id == workflow_id)
            )
            workflow = wf_result.scalars().first()
            workflow.released_definition_id = draft.id
            workflow.workflow_definition = draft.workflow_json
            workflow.workflow_configurations = draft.workflow_configurations
            workflow.template_context_variables = draft.template_context_variables

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(draft)
        return draft

    async def discard_workflow_draft(
        self,
        workflow_id: int,
    ) -> None:
        """Delete the current draft version."""
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowDefinitionModel).where(
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowDefinitionModel.status == "draft",
                )
            )
            draft = result.scalars().first()
            if not draft:
                raise ValueError(f"No draft exists for workflow {workflow_id}")

            await session.delete(draft)

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e

    async def revert_to_version(
        self,
        workflow_id: int,
        definition_id: int,
    ) -> WorkflowDefinitionModel:
        """Create a new draft from an archived version's snapshot.

        Raises ValueError if a draft already exists (must discard first).
        """
        async with self.async_session() as session:
            organization_id = await self._lock_workflow_model_catalog(
                session, workflow_id
            )
            # Ensure no existing draft
            draft_result = await session.execute(
                select(WorkflowDefinitionModel).where(
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowDefinitionModel.status == "draft",
                )
            )
            if draft_result.scalars().first():
                raise ValueError(
                    f"Draft already exists for workflow {workflow_id}. "
                    "Discard it before reverting."
                )

            # Fetch the source version
            source_result = await session.execute(
                select(WorkflowDefinitionModel).where(
                    WorkflowDefinitionModel.id == definition_id,
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                )
            )
            source = source_result.scalars().first()
            if not source:
                raise ValueError(
                    f"Version {definition_id} not found for workflow {workflow_id}"
                )

            restored = await inline_workflow_settings(
                session, organization_id, source.workflow_configurations or {}
            )
            if has_unresolved_legacy_settings(restored):
                # Keep the review marker, leave retired secrets on the original.
                restored = dict(restored)
                restored.pop("model_configuration_v2_override", None)
                restored.pop("model_overrides", None)
            await self._check_workflow_model_references(
                session, organization_id, restored
            )
            next_version = await self._next_version_number(session, workflow_id)

            # Create new draft from the source snapshot
            draft = WorkflowDefinitionModel(
                workflow_id=workflow_id,
                workflow_json=source.workflow_json,
                workflow_configurations=restored,
                template_context_variables=source.template_context_variables,
                status="draft",
                version_number=next_version,
                is_current=False,
            )
            session.add(draft)

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(draft)
        return draft

    async def get_draft_version(
        self,
        workflow_id: int,
    ) -> WorkflowDefinitionModel | None:
        """Get the draft version for a workflow, or None if no draft exists."""
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowDefinitionModel).where(
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowDefinitionModel.status == "draft",
                )
            )
            return result.scalars().first()

    async def get_definition_configurations(
        self,
        definition_id: int | None,
        *,
        organization_id: int,
    ) -> dict:
        """Load the configuration document for one workflow definition.

        Callers that need configuration *before* a run row exists must read the
        definition the run will bind to. ``WorkflowModel.workflow_configurations``
        is a legacy column kept in sync with the draft, so reading it here would
        let unpublished edits change live call behaviour.

        Scoping is mandatory: the lookup joins through ``WorkflowModel`` so a
        definition id belonging to another tenant returns ``{}`` rather than
        that tenant's configuration.
        """
        if definition_id is None:
            return {}
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowDefinitionModel.workflow_configurations)
                .join(
                    WorkflowModel,
                    WorkflowModel.id == WorkflowDefinitionModel.workflow_id,
                )
                .where(
                    WorkflowDefinitionModel.id == definition_id,
                    WorkflowModel.organization_id == organization_id,
                )
            )
            return result.scalar_one_or_none() or {}

    async def get_workflow_versions(
        self,
        workflow_id: int,
        limit: int | None = None,
        offset: int = 0,
        version_number: int | None = None,
        status: str | None = None,
    ) -> list[WorkflowDefinitionModel]:
        """List versions for a workflow, newest first.

        When `limit` is provided, returns at most `limit` rows starting from
        `offset` — used by the version history panel to page through long
        histories without dragging the full `workflow_json` payload for every
        version on every open.
        """
        async with self.async_session() as session:
            query = (
                select(WorkflowDefinitionModel)
                .where(
                    WorkflowDefinitionModel.workflow_id == workflow_id,
                    WorkflowDefinitionModel.status.in_(
                        ["published", "draft", "archived"]
                    ),
                )
                .order_by(WorkflowDefinitionModel.version_number.desc())
            )
            if version_number is not None:
                query = query.where(
                    WorkflowDefinitionModel.version_number == version_number
                )
            if status is not None:
                query = query.where(WorkflowDefinitionModel.status == status)
            if offset:
                query = query.offset(offset)
            if limit is not None:
                query = query.limit(limit)
            result = await session.execute(query)
            return result.scalars().all()

    async def get_all_workflows(
        self, user_id: int = None, organization_id: int = None, status: str = None
    ) -> list[WorkflowModel]:
        async with self.async_session() as session:
            query = select(WorkflowModel).options(
                selectinload(WorkflowModel.current_definition)
            )

            if organization_id:
                # Filter by organization_id when provided
                query = query.where(WorkflowModel.organization_id == organization_id)
            elif user_id:
                # Fallback to user_id for backwards compatibility
                query = query.where(WorkflowModel.user_id == user_id)

            # Filter by status if provided
            if status:
                query = query.where(WorkflowModel.status == status)

            result = await session.execute(query)
            return result.scalars().all()

    async def get_all_workflows_for_listing(
        self,
        organization_id: int,
        status: str | None = None,
        *,
        folder_id: int | None = None,
        uncategorized: bool = False,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> list[WorkflowModel]:
        """Load lightweight agent rows, sorting before slicing paged requests.

        The legacy list and MCP callers omit limit to retrieve the whole scope.
        """
        async with self.async_session() as session:
            query = select(WorkflowModel).options(
                load_only(
                    WorkflowModel.id,
                    WorkflowModel.name,
                    WorkflowModel.status,
                    WorkflowModel.created_at,
                    WorkflowModel.folder_id,
                    WorkflowModel.workflow_uuid,
                )
            )

            query = query.where(WorkflowModel.organization_id == organization_id)
            if status:
                query = query.where(WorkflowModel.status == status)
            if folder_id is not None:
                query = query.where(WorkflowModel.folder_id == folder_id)
            elif uncategorized:
                query = query.where(WorkflowModel.folder_id.is_(None))

            if limit is not None:
                column = {
                    "id": WorkflowModel.id,
                    "name": func.lower(WorkflowModel.name),
                    "created_at": WorkflowModel.created_at,
                }[sort_by]
                order = [column] if sort_by == "id" else [column, WorkflowModel.id]
                if sort_order == "desc":
                    order = [field.desc() for field in order]
                query = query.order_by(*order).offset(offset).limit(limit)

            result = await session.execute(query)
            return result.scalars().all()

    async def get_workflow_counts(self, organization_id: int) -> dict[str, int]:
        """Count all agent sections from the same organization snapshot."""
        active = WorkflowModel.status == "active"
        query = select(
            func.count().label("total"),
            func.count().filter(active).label("active"),
            func.count().filter(WorkflowModel.status == "archived").label("archived"),
            func.count()
            .filter(active, WorkflowModel.folder_id.is_(None))
            .label("uncategorized"),
        ).where(WorkflowModel.organization_id == organization_id)
        async with self.async_session() as session:
            return dict((await session.execute(query)).mappings().one())

    async def get_workflow_organization_id(self, workflow_id: int) -> int | None:
        """Fetch only the organization_id for a workflow. Lightweight query."""
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowModel.organization_id).where(
                    WorkflowModel.id == workflow_id
                )
            )
            return result.scalar_one_or_none()

    async def has_published_workflow(
        self, workflow_id: int, organization_id: int
    ) -> bool:
        """Check publication without loading the graph for a public link preview."""
        async with tenant_read(self.async_session, organization_id) as session:
            released_id = await session.scalar(
                select(WorkflowModel.released_definition_id).where(
                    WorkflowModel.id == workflow_id,
                    WorkflowModel.organization_id == organization_id,
                )
            )
            return released_id is not None

    async def get_workflow(
        self,
        workflow_id: int,
        user_id: int | None = None,
        organization_id: int | None = None,
    ) -> WorkflowModel | None:
        """Fetch a workflow by id, scoped to a tenant.

        Scoping is mandatory: pass ``organization_id`` (preferred) or
        ``user_id``. A fully unscoped lookup would let a request-supplied id
        reach another tenant's workflow. System/runtime paths that only have a
        ``workflow_id`` and derive the org from the workflow itself (e.g.
        inbound telephony routing) must call ``get_workflow_by_id`` instead —
        the explicit unscoped variant.
        """
        if user_id is None and organization_id is None:
            raise ValueError(
                "get_workflow requires organization_id (preferred) or user_id "
                "for tenant scoping; use get_workflow_by_id for unscoped "
                "system lookups."
            )
        async with tenant_read(self.async_session, organization_id) as session:
            query = (
                select(WorkflowModel)
                .options(
                    selectinload(WorkflowModel.current_definition),
                    selectinload(WorkflowModel.released_definition),
                )
                .where(WorkflowModel.id == workflow_id)
            )

            if organization_id:
                # Filter by organization_id when provided
                query = query.where(WorkflowModel.organization_id == organization_id)
            elif user_id:
                # Fallback to user_id for backwards compatibility
                query = query.where(WorkflowModel.user_id == user_id)

            result = await session.execute(query)
            return result.scalars().first()

    async def get_workflow_by_id(self, workflow_id: int) -> WorkflowModel | None:
        """Fetch a workflow by id WITHOUT tenant scoping.

        Explicit unscoped variant of ``get_workflow``. Only for system/runtime
        contexts that legitimately have just a workflow_id and derive the org
        from the workflow itself (e.g. inbound telephony). Never call this with
        a request-supplied id on a user-facing path.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowModel)
                .options(
                    selectinload(WorkflowModel.current_definition),
                    selectinload(WorkflowModel.released_definition),
                )
                .where(
                    WorkflowModel.id == workflow_id,
                    WorkflowModel.organization_id.in_(OrganizationModel.active_ids()),
                )
            )
            return result.scalars().first()

    async def get_workflow_by_uuid(
        self, workflow_uuid: str, organization_id: int
    ) -> WorkflowModel | None:
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowModel)
                .options(
                    selectinload(WorkflowModel.current_definition),
                    selectinload(WorkflowModel.released_definition),
                )
                .where(
                    WorkflowModel.workflow_uuid == workflow_uuid,
                    WorkflowModel.organization_id == organization_id,
                )
            )
            return result.scalars().first()

    async def get_workflow_by_uuid_unscoped(
        self, workflow_uuid: str
    ) -> WorkflowModel | None:
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowModel)
                .options(
                    selectinload(WorkflowModel.current_definition),
                    selectinload(WorkflowModel.released_definition),
                )
                .where(
                    WorkflowModel.workflow_uuid == workflow_uuid,
                    WorkflowModel.organization_id.in_(OrganizationModel.active_ids()),
                )
            )
            return result.scalars().first()

    async def update_workflow(
        self,
        workflow_id: int,
        name: str | None,
        workflow_definition: dict | None,
        template_context_variables: dict | None,
        workflow_configurations: dict | None,
        user_id: int = None,
        organization_id: int = None,
        expected_workflow_configurations: dict | None = None,
    ) -> WorkflowModel:
        """
        Update an existing workflow in the database.

        Name changes are applied directly to the workflow.
        Definition/config/template_var changes are saved as a draft version
        via save_workflow_draft, keeping the published version unchanged.

        Args:
            workflow_id: The ID of the workflow to update
            name: The new name for the workflow
            workflow_definition: The new workflow definition
            template_context_variables: The template context variables
            workflow_configurations: The workflow configurations
            user_id: The user ID (for backwards compatibility)
            organization_id: The organization ID

        Returns:
            The updated WorkflowModel

        Raises:
            ValueError: If the workflow with the given ID is not found
        """
        has_versioned_changes = any(
            value is not None
            for value in (
                workflow_definition,
                workflow_configurations,
                template_context_variables,
            )
        )
        async with self.async_session() as session:
            query = select(WorkflowModel).where(WorkflowModel.id == workflow_id)
            # A rename returns this instance after the session closes. Draft
            # saves reload both definitions below via get_workflow instead.
            if not has_versioned_changes:
                query = query.options(
                    selectinload(WorkflowModel.current_definition),
                    selectinload(WorkflowModel.released_definition),
                )

            if organization_id:
                query = query.where(WorkflowModel.organization_id == organization_id)
            elif user_id:
                query = query.where(WorkflowModel.user_id == user_id)

            result = await session.execute(query)
            workflow = result.scalars().first()
            if not workflow:
                raise ValueError(f"Workflow with ID {workflow_id} not found")

            # Name is a workflow-level field, not versioned
            if name is not None:
                workflow.name = name

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(workflow)

        # Save versioned changes as a draft
        if has_versioned_changes:
            await self.save_workflow_draft(
                workflow_id=workflow_id,
                workflow_definition=workflow_definition,
                workflow_configurations=workflow_configurations,
                template_context_variables=template_context_variables,
                expected_workflow_configurations=expected_workflow_configurations,
            )
            # Re-fetch with updated state
            workflow = await self.get_workflow(
                workflow_id, user_id=user_id, organization_id=organization_id
            )

        return workflow

    async def get_workflows_by_ids(
        self, workflow_ids: list[int], organization_id: int
    ) -> list[WorkflowModel]:
        """Get workflows by IDs for a specific organization"""
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowModel).where(
                    WorkflowModel.id.in_(workflow_ids),
                    WorkflowModel.organization_id == organization_id,
                )
            )
            return result.scalars().all()

    async def get_workflow_name(
        self, workflow_id: int, user_id: int = None, organization_id: int = None
    ) -> Optional[str]:
        """Get just the workflow name by ID"""
        async with self.async_session() as session:
            query = select(WorkflowModel.name).where(WorkflowModel.id == workflow_id)

            if organization_id:
                # Filter by organization_id when provided
                query = query.where(WorkflowModel.organization_id == organization_id)
            elif user_id:
                # Fallback to user_id for backwards compatibility
                query = query.where(WorkflowModel.user_id == user_id)

            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def update_workflow_status(
        self,
        workflow_id: int,
        status: str,
        organization_id: int,
    ) -> WorkflowModel:
        """
        Update the status of a workflow.

        Args:
            workflow_id: The ID of the workflow to update
            status: The new status (active/archived)
            organization_id: The organization ID. Required and always filtered
                on: this is a mutation, so an unscoped query would let a caller
                archive another org's workflow (tenant-isolation bypass).

        Returns:
            The updated WorkflowModel

        Raises:
            ValueError: If the workflow is not found
        """
        async with self.async_session() as session:
            await ModelConnectionClient._lock_catalog(self, session, organization_id)
            query = (
                select(WorkflowModel)
                .options(
                    selectinload(WorkflowModel.current_definition),
                    selectinload(WorkflowModel.released_definition),
                )
                .where(
                    WorkflowModel.id == workflow_id,
                    WorkflowModel.organization_id == organization_id,
                )
            )

            result = await session.execute(query)
            workflow = result.scalars().first()

            if not workflow:
                raise ValueError(f"Workflow with ID {workflow_id} not found")

            if status == "active":
                await self._check_workflow_model_references(
                    session, organization_id, workflow.workflow_configurations
                )
                definitions = await session.scalars(
                    select(WorkflowDefinitionModel.workflow_configurations).where(
                        WorkflowDefinitionModel.workflow_id == workflow_id,
                        WorkflowDefinitionModel.status.in_(("draft", "published")),
                    )
                )
                for configuration in definitions:
                    await self._check_workflow_model_references(
                        session, organization_id, configuration
                    )
            workflow.status = status

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(workflow)
        return workflow

    async def move_workflow_to_folder(
        self,
        workflow_id: int,
        folder_id: int | None,
        organization_id: int,
    ) -> WorkflowModel:
        """Set (or clear) a workflow's folder.

        Pass ``folder_id=None`` to move the workflow to "Uncategorized". The
        caller must validate that ``folder_id`` belongs to ``organization_id``
        before calling (the FK only proves the folder exists, not ownership).

        ``organization_id`` is required and always filtered on: this is a
        mutation, so an unscoped query would let a caller move another org's
        workflow (tenant-isolation bypass).

        Raises:
            ValueError: If the workflow is not found within the organization.
        """
        async with self.async_session() as session:
            query = select(WorkflowModel).where(
                WorkflowModel.id == workflow_id,
                WorkflowModel.organization_id == organization_id,
            )

            result = await session.execute(query)
            workflow = result.scalars().first()

            if not workflow:
                raise ValueError(f"Workflow with ID {workflow_id} not found")

            workflow.folder_id = folder_id

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e
            await session.refresh(workflow)
        return workflow

    async def get_workflow_run_count(self, workflow_id: int) -> int:
        """Get the count of runs for a workflow."""
        async with self.async_session() as session:
            result = await session.execute(
                select(func.count(WorkflowRunModel.id)).where(
                    WorkflowRunModel.workflow_id == workflow_id
                )
            )
            return result.scalar() or 0

    async def update_definition_node_summaries(
        self, definition_id: int, node_summaries: dict
    ) -> None:
        """Update the node_summaries field within a workflow definition's workflow_json.

        Args:
            definition_id: The ID of the WorkflowDefinitionModel to update
            node_summaries: Dict mapping node_id to summary data
                (e.g. {"summary": "...", "trace_url": "..."})
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowDefinitionModel).where(
                    WorkflowDefinitionModel.id == definition_id
                )
            )
            definition = result.scalars().first()
            if not definition:
                return

            workflow_json = dict(definition.workflow_json)
            workflow_json["node_summaries"] = node_summaries
            definition.workflow_json = workflow_json

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                raise e

    async def get_workflow_run_counts(self, workflow_ids: list[int]) -> dict[int, int]:
        """Get run counts for multiple workflows in a single query.

        Args:
            workflow_ids: List of workflow IDs to get counts for

        Returns:
            Dict mapping workflow_id to run count
        """
        if not workflow_ids:
            return {}

        async with self.async_session() as session:
            result = await session.execute(
                select(
                    WorkflowRunModel.workflow_id,
                    func.count(WorkflowRunModel.id).label("run_count"),
                )
                .where(WorkflowRunModel.workflow_id.in_(workflow_ids))
                .group_by(WorkflowRunModel.workflow_id)
            )
            rows = result.all()

            # Build dict with counts, defaulting to 0 for workflows with no runs
            counts = {workflow_id: 0 for workflow_id in workflow_ids}
            for workflow_id, run_count in rows:
                counts[workflow_id] = run_count

            return counts

    async def get_organization_disposition_codes(
        self, organization_id: int
    ) -> list[str]:
        """Every disposition code observed across an organization's workflows.

        ``add_call_disposition_code`` learns codes per workflow as runs finish,
        which is what the per-workflow run filters offer. Org-wide filters need
        the union, and it is the only way custom mapped codes (``XFER``,
        ``DNC``, ...) can be offered at all - those exist nowhere in our enums.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowModel.call_disposition_codes).where(
                    WorkflowModel.organization_id == organization_id
                )
            )

            codes: list[str] = []
            seen: set[str] = set()
            for (stored,) in result.all():
                if not isinstance(stored, dict):
                    continue
                for code in stored.get("disposition_codes") or []:
                    if isinstance(code, str) and code and code not in seen:
                        seen.add(code)
                        codes.append(code)

            return codes

    async def add_call_disposition_code(
        self, workflow_id: int, disposition_code: str
    ) -> None:
        """Add a disposition code to the workflow's call_disposition_codes if not already present.

        The codes are stored as {"disposition_codes": ["code1", "code2", ...]}.
        """
        if not disposition_code:
            return

        async with self.async_session() as session:
            result = await session.execute(
                select(WorkflowModel)
                .where(WorkflowModel.id == workflow_id)
                .with_for_update()
            )
            workflow = result.scalars().first()
            if not workflow:
                return

            existing = workflow.call_disposition_codes or {}
            codes = list(existing.get("disposition_codes", []))
            if disposition_code in codes:
                return

            codes.append(disposition_code)
            workflow.call_disposition_codes = {"disposition_codes": codes}

            try:
                await session.commit()
            except Exception as e:
                await session.rollback()
                logger.error(
                    f"Failed to add disposition code '{disposition_code}' "
                    f"to workflow {workflow_id}: {e}"
                )
                raise
