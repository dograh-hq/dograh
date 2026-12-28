"""Transaction boundary for converting saved model bindings, one workspace at a time."""

import json
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import exists, select, text
from sqlalchemy.orm import load_only

from api.db.base_client import BaseDBClient
from api.db.model_connection_client import DEFAULT_KEY, ModelCatalogNotFound
from api.db.models import (
    InlineModelMigrationModel,
    NamedModelConfigurationModel,
    OrganizationConfigurationModel,
    OrganizationModel,
    ProviderConnectionModel,
    WorkflowDefinitionModel,
    WorkflowModel,
)
from api.schemas.model_connections import has_unresolved_legacy_settings

BINDING = "model_configuration_override"


def _digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


async def _catalog(session, organization_id):
    from api.services.configuration.model_connections import ModelCatalog

    async def active(model):
        rows = await session.scalars(
            select(model).where(
                model.organization_id == organization_id, model.is_active.is_(True)
            )
        )
        return {row.uuid: row for row in rows}

    default_uuid = await session.scalar(
        select(OrganizationConfigurationModel.value).where(
            OrganizationConfigurationModel.organization_id == organization_id,
            OrganizationConfigurationModel.key == DEFAULT_KEY,
        )
    )
    return ModelCatalog(
        organization_id,
        default_uuid,
        await active(NamedModelConfigurationModel),
        await active(ProviderConnectionModel),
    )


async def inline_workflow_settings(session, organization_id, settings):
    """The caller holds the catalog lock. Expand old writers' partial choices once."""
    from api.services.configuration.model_connections import (
        is_inline_model_configuration,
    )

    override = settings.get(BINDING)
    if organization_id is None or is_inline_model_configuration(override):
        return settings
    if has_unresolved_legacy_settings(settings):
        # Reverting history must not silently replace a retired voice with the
        # workspace default. Leave the row for explicit repair in the editor.
        return settings
    catalog = await _catalog(session, organization_id)
    try:
        inline = await catalog.inline(override)
    except (HTTPException, ValidationError) as exc:
        if isinstance(exc, HTTPException) and exc.status_code == 404:
            raise ModelCatalogNotFound(exc.detail) from None
        raise ValueError("Review the agent's model settings before saving.") from None
    return {**settings, BINDING: inline} if inline else settings


async def _workspace_settings(session, organization_id, *, lock):
    # The workflow mirror can be a draft, a release, or neither. Never copy
    # settings between rows, even for two drafts with the same version number.
    for model, kind in (
        (WorkflowModel, "workflow"),
        (WorkflowDefinitionModel, "definition"),
    ):
        statement = select(model).options(
            load_only(model.id, model.workflow_configurations)
        )
        if model is WorkflowDefinitionModel:
            statement = statement.join(
                WorkflowModel, WorkflowModel.id == model.workflow_id
            )
        if lock:
            statement = statement.with_for_update(of=model)
        rows = await session.scalars(
            statement.where(WorkflowModel.organization_id == organization_id)
            .order_by(model.id)
            .execution_options(populate_existing=True)
        )
        for row in rows:
            yield f"{kind}/{row.id}", row


class InlineModelClient(BaseDBClient):
    async def pending_inline_workspaces(self, *, after=0, limit=250):
        async with self.async_session() as session:
            return list(
                await session.scalars(
                    select(OrganizationModel.id)
                    .where(
                        OrganizationModel.id > after,
                        OrganizationModel.deleted_at.is_(None),
                        exists().where(
                            WorkflowModel.organization_id == OrganizationModel.id
                        ),
                        ~exists().where(
                            InlineModelMigrationModel.organization_id
                            == OrganizationModel.id
                        ),
                    )
                    .order_by(OrganizationModel.id)
                    .limit(limit)
                )
            )

    async def inline_migration_status(self, organization_id):
        async with self.async_session() as session:
            record = await session.get(InlineModelMigrationModel, organization_id)
            if record is None:
                return {"state": "pending"}
            return {
                "state": record.state,
                "converted": len(record.journal),
                "issues": record.issues,
            }

    async def migrate_inline_models(self, organization_id, *, action="dry-run"):
        """An interrupted transaction leaves neither a partial conversion nor a marker."""
        if action not in {"dry-run", "apply", "retry", "undo"}:
            raise ValueError("Unknown migration action")
        async with self.async_session() as session:
            writing = action != "dry-run"
            if not writing and not session.in_transaction():
                # Permit a true read-only replica. The catalog and all versions
                # must come from the same snapshot without blocking editors.
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
            await session.execute(text("SET LOCAL lock_timeout = '2s'"))
            await session.execute(text("SET LOCAL statement_timeout = '30s'"))
            # This is also the serialization point for catalog mutations, draft
            # saves, publish, restore and agent creation. Re-read after locking.
            workspace = select(OrganizationModel.id).where(
                OrganizationModel.id == organization_id,
                OrganizationModel.deleted_at.is_(None),
            )
            if writing:
                workspace = workspace.with_for_update(skip_locked=True)
            if await session.scalar(workspace) is None:
                return {"skipped": 1}
            record = await session.get(InlineModelMigrationModel, organization_id)
            if action == "apply" and record is not None:
                return {"completed": 1}
            if action == "undo" and record is None:
                return {"skipped": 1}
            counts = Counter()
            journal = dict(record.journal) if record else {}
            issues = {}
            catalog = (
                None if action == "undo" else await _catalog(session, organization_id)
            )
            cache = {}
            async for ref, row in _workspace_settings(
                session, organization_id, lock=writing
            ):
                settings = row.workflow_configurations
                if action == "undo":
                    entry = journal.get(ref)
                    if entry is None:
                        continue
                    if (
                        not isinstance(settings, dict)
                        or _digest(settings.get(BINDING)) != entry["digest"]
                    ):
                        counts["edited"] += 1
                        issues[ref] = "edited"
                        continue
                    restored = dict(settings)
                    restored.pop(BINDING, None)
                    restored.update(entry["before"])
                    row.workflow_configurations = restored
                    del journal[ref]
                    counts["restored"] += 1
                    continue
                if not isinstance(settings, dict):
                    issues[ref] = "invalid_document"
                    counts["invalid_document"] += 1
                    continue
                old = settings.get(BINDING)
                if has_unresolved_legacy_settings(settings):
                    # Pre-V3 rows for which the catalog backfill could not
                    # recover a unique active account must stay reviewable.
                    # Never interpret or copy a retired credential here.
                    issues[ref] = "legacy_unresolved"
                    counts["legacy_unresolved"] += 1
                    continue
                key = _digest(old)
                if key not in cache:
                    try:
                        candidate = await catalog.inline(old)
                        cache[key] = (
                            candidate,
                            "unconfigured" if candidate is None else None,
                        )
                    except (HTTPException, ValidationError) as exc:
                        # A broken resolver must abort this workspace for retry,
                        # never mark a programming error as a customer issue.
                        if isinstance(exc, HTTPException) and exc.status_code >= 500:
                            raise
                        # Never log values or validation input, including old credentials.
                        cache[key] = (None, "invalid_binding")
                candidate, issue = cache[key]
                if issue:
                    counts[issue] += 1
                    issues[ref] = issue
                elif candidate == old:
                    counts["inline"] += 1
                else:
                    counts["converted"] += 1
                    if not writing:
                        continue
                    # Only a schema-validated model override is journaled. No
                    # workflow graph, retired keys, account data or run snapshot.
                    journal[ref] = {
                        "before": {BINDING: old} if BINDING in settings else {},
                        "digest": _digest(candidate),
                    }
                    row.workflow_configurations = {**settings, BINDING: candidate}
            if writing:
                if record is None:
                    record = InlineModelMigrationModel(organization_id=organization_id)
                    session.add(record)
                if action == "undo":
                    # A discarded draft no longer has a binding to restore.
                    journal = {ref: journal[ref] for ref in issues}
                record.state = "undone" if action == "undo" else "complete"
                record.journal = journal
                record.issues = issues
                record.updated_at = datetime.now(UTC)
                await session.commit()
            return dict(counts)
