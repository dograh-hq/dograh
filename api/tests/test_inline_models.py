"""One-release conversion against PostgreSQL, with synthetic local credentials."""

from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.db.inline_models import BINDING
from api.db.models import (
    InlineModelMigrationModel,
    OrganizationModel,
    WorkflowDefinitionModel,
    WorkflowModel,
)
from api.services.configuration import model_connections as models
from api.tasks.inline_models import migrate_inline_models


async def organization(session):
    org = OrganizationModel(provider_id=str(uuid4()))
    session.add(org)
    await session.flush()
    return org.id


async def account(client, org, key, provider="openai"):
    return await client.create_provider_connection(
        org,
        name=key,
        provider=provider,
        credentials={"api_key": key},
        connection_settings={},
    )


def selection(row, **settings):
    return {"provider_connection_uuid": row.uuid, "settings": settings}


def pipeline(row, voice="alloy"):
    return {
        "version": 3,
        "mode": "pipeline",
        "llm": selection(row, model="gpt-4.1", temperature=0.4),
        "stt": selection(row),
        "tts": selection(row, voice=voice),
    }


async def seed(client, org, spec):
    named = await client.create_named_model_configuration(
        org, name="Initial", configuration=spec
    )
    await client.set_default_named_model_configuration(org, named.uuid)
    return named


async def legacy_rows(session, org, mirror, definitions):
    workflow = WorkflowModel(
        organization_id=org, name="Agent", workflow_configurations=mirror
    )
    session.add(workflow)
    await session.flush()
    rows = []
    for i, (status, settings) in enumerate(definitions):
        row = WorkflowDefinitionModel(
            workflow_id=workflow.id,
            status=status,
            version_number=i + 1,
            workflow_configurations=settings,
            is_current=status == "published",
            extra_metadata={"version_name": "original"},
        )
        session.add(row)
        await session.flush()
        if row.is_current:
            workflow.released_definition_id = row.id
        rows.append(row)
    await session.commit()
    return workflow, rows


async def test_conversion_preserves_each_version_and_undo_skips_edits(
    db_session, async_session, monkeypatch
):
    org = await organization(async_session)
    primary = await account(db_session, org, "local-private")
    alternate = await account(db_session, org, "local-alternate")
    await seed(db_session, org, pipeline(primary))
    special = pipeline(primary, "nova")
    special["embeddings"] = selection(primary)
    special["llm_fallback"] = {
        "rules": [
            {
                "condition": {"type": "error"},
                "target": selection(alternate, model="gpt-4.1-mini"),
            },
            {
                "condition": {"type": "no_output", "after_ms": 600},
                "target": selection(alternate),
            },
        ]
    }
    named = await db_session.create_named_model_configuration(
        org, name="Special", configuration=special
    )
    old = {
        "model_configuration_uuid": named.uuid,
        "embeddings": None,
        "llm": {
            "provider_connection_uuid": alternate.uuid,
            "settings": {"temperature": 0.7},
        },
    }
    workflow, (release, draft, archived, second_draft) = await legacy_rows(
        async_session,
        org,
        {"dictionary": "keep", BINDING: None},
        [
            ("published", {"max_call_duration": 240}),
            ("draft", {BINDING: old}),
            ("archived", {BINDING: {"model_configuration_uuid": named.uuid}}),
            ("draft", {BINDING: {"tts": {"settings": {"voice": "echo"}}}}),
        ],
    )
    before = await models.resolve_model_configuration(org, old)
    assert org in await db_session.pending_inline_workspaces()
    assert await db_session.migrate_inline_models(org) == {"converted": 5}
    assert draft.workflow_configurations == {BINDING: old}
    assert await db_session.inline_migration_status(org) == {"state": "pending"}
    assert await db_session.migrate_inline_models(org, action="apply") == {
        "converted": 5
    }
    assert org not in await db_session.pending_inline_workspaces()
    assert await db_session.migrate_inline_models(org, action="apply") == {
        "completed": 1
    }
    assert await db_session.migrate_inline_models(org) == {"inline": 5}
    assert workflow.released_definition_id == release.id
    assert release.workflow_configurations["max_call_duration"] == 240
    assert (
        release.workflow_configurations[BINDING]["tts"]["settings"]["voice"] == "alloy"
    )
    assert draft.workflow_configurations[BINDING]["tts"]["settings"]["voice"] == "nova"
    assert (
        second_draft.workflow_configurations[BINDING]["tts"]["settings"]["voice"]
        == "echo"
    )
    assert archived.workflow_configurations[BINDING]["embeddings"] == selection(primary)
    assert archived.extra_metadata == {"version_name": "original"}
    assert archived.status == "archived" and draft.status == "draft"
    inline = draft.workflow_configurations[BINDING]
    assert inline["embeddings"] is None
    assert inline["llm"] == selection(alternate, model="gpt-4.1", temperature=0.7)
    assert inline["llm_fallback"] == special["llm_fallback"]
    assert "model_configuration_uuid" not in inline
    ledger = await async_session.get(InlineModelMigrationModel, org)
    for value in (inline, ledger.journal):
        for secret in (
            "local-private",
            "local-alternate",
            "api_key",
            "connection_settings",
        ):
            assert secret not in str(value)

    monkeypatch.setattr(
        models, "get_default_model_configuration", AsyncMock(side_effect=AssertionError)
    )
    after = await models.resolve_model_configuration(org, inline)
    assert after.snapshot["services"] == before.snapshot["services"]
    assert after.snapshot["llm_fallback"] == before.snapshot["llm_fallback"]
    api = await models.resolve_model_configuration(
        org,
        inline,
        api_override={"model_configuration_uuid": named.uuid},
        pre_call_override={"tts": {"settings": {"voice": "shimmer"}}},
    )
    assert api.effective.tts.voice == "shimmer"
    await db_session.update_provider_connection(
        org, alternate.uuid, changes={"credentials": {"api_key": "rotated"}}
    )
    assert (
        await models.resolve_model_configuration(org, inline)
    ).effective.llm.api_key == "rotated"
    edited = deepcopy(inline)
    edited["tts"]["settings"]["voice"] = "user edit"
    draft.workflow_configurations = {BINDING: edited}
    workflow.workflow_configurations = {
        **workflow.workflow_configurations,
        "dictionary": "new",
    }
    await async_session.commit()
    assert await db_session.migrate_inline_models(org, action="undo") == {
        "restored": 4,
        "edited": 1,
    }
    assert workflow.workflow_configurations == {"dictionary": "new", BINDING: None}
    assert release.workflow_configurations == {"max_call_duration": 240}
    assert draft.workflow_configurations == {BINDING: edited}
    assert archived.workflow_configurations[BINDING] == {
        "model_configuration_uuid": named.uuid
    }
    assert org not in await db_session.pending_inline_workspaces()


async def test_invalid_or_foreign_rows_are_preserved_and_excluded_from_journal(
    db_session, async_session
):
    org = await organization(async_session)
    other = await organization(async_session)
    foreign = await account(db_session, other, "foreign")
    own = await account(db_session, org, "local")
    retired = await account(db_session, org, "unused", "lmnt")
    await seed(db_session, org, pipeline(own))
    bad = [
        {"model_configuration_uuid": str(uuid4())},
        {"tts": selection(foreign)},
        {"tts": selection(retired)},
        {"llm": {"settings": {"api_key": "secret"}}},
    ]
    workflow, rows = await legacy_rows(
        async_session, org, {}, [("draft", {BINDING: x}) for x in bad]
    )
    other_workflow, _ = await legacy_rows(async_session, other, {}, [])
    expected = {"converted": 1, "invalid_binding": len(bad)}
    assert await db_session.migrate_inline_models(org, action="apply") == expected
    assert all(
        row.workflow_configurations == {BINDING: orig} for row, orig in zip(rows, bad)
    )
    assert BINDING in workflow.workflow_configurations
    assert other_workflow.workflow_configurations == {}
    ledger = await async_session.get(InlineModelMigrationModel, org)
    assert len(ledger.issues) == len(bad) and len(ledger.journal) == 1
    assert "secret" not in str(ledger.journal) + str(ledger.issues)
    assert await db_session.migrate_inline_models(other, action="apply") == {
        "unconfigured": 1
    }
    assert other_workflow.workflow_configurations == {}


async def test_v1_and_legacy_writers_take_copies_and_preserve_dormant_settings(
    db_session, async_session
):
    org = await organization(async_session)
    connection = await account(db_session, org, "key")
    config = pipeline(connection)
    config["realtime"] = selection(connection, model="gpt-realtime")
    await seed(db_session, org, config)
    blank = await db_session.create_workflow("Blank", {}, None, org)
    builder = await db_session.create_builder_workflow(
        workflow_uuid=str(uuid4()),
        name="Builder",
        workflow_definition={},
        user_id=None,
        organization_id=org,
    )
    original = blank.workflow_configurations[BINDING]
    assert original["realtime"] == config["realtime"]
    assert original["llm_fallback"] == {"rules": []}
    for agent in [blank, builder]:
        v1 = await async_session.get(
            WorkflowDefinitionModel, agent.released_definition_id
        )
        assert (
            v1.workflow_configurations
            == agent.workflow_configurations
            == {BINDING: original}
        )
    await seed(db_session, org, pipeline(connection, "echo"))
    draft = await db_session.save_workflow_draft(
        blank.id, workflow_configurations={"dictionary": "hello"}
    )
    assert draft.workflow_configurations[BINDING] == original
    replacement = await db_session.create_named_model_configuration(
        org, name="Old client", configuration=pipeline(connection, "nova")
    )
    draft = await db_session.save_workflow_draft(
        blank.id,
        workflow_configurations={
            BINDING: {"model_configuration_uuid": replacement.uuid}
        },
    )
    assert draft.workflow_configurations[BINDING]["tts"]["settings"]["voice"] == "nova"
    assert "model_configuration_uuid" not in draft.workflow_configurations[BINDING]
    await db_session.publish_workflow_draft(blank.id)
    assert (
        await models.resolve_model_configuration(
            org, original, api_override={"mode": "realtime"}
        )
    ).effective.is_realtime


async def test_unexpected_resolver_failure_leaves_workspace_pending(
    db_session, async_session, monkeypatch
):
    org = await organization(async_session)
    workflow, _ = await legacy_rows(async_session, org, {}, [])
    monkeypatch.setattr(
        models.ModelCatalog, "inline", AsyncMock(side_effect=TypeError("unexpected"))
    )
    with pytest.raises(TypeError, match="unexpected"):
        await db_session.migrate_inline_models(org, action="apply")
    assert workflow.workflow_configurations == {}
    assert await db_session.inline_migration_status(org) == {"state": "pending"}


async def test_background_sweep_retries_errors_and_respects_pause(
    monkeypatch, db_session
):
    pending = AsyncMock(side_effect=[[1, 2], []])
    apply = AsyncMock(side_effect=[RuntimeError("omitted"), {"converted": 1}])
    monkeypatch.setattr(db_session, "pending_inline_workspaces", pending)
    monkeypatch.setattr(db_session, "migrate_inline_models", apply)
    monkeypatch.setenv("INLINE_MODEL_MIGRATION_PAUSED", "true")
    await migrate_inline_models({})
    pending.assert_not_awaited()
    monkeypatch.delenv("INLINE_MODEL_MIGRATION_PAUSED")
    await migrate_inline_models({})
    assert apply.await_count == 2
    pending.assert_awaited_with(after=2)


async def test_fresh_workspace_setup_is_explicit_scoped_and_one_time(
    db_session, async_session
):
    from api.db.model_connection_client import (
        ModelCatalogConflict,
        ModelCatalogNotFound,
    )
    from api.services.configuration.ai_model_configuration import (
        get_resolved_ai_model_configuration,
    )

    org = await organization(async_session)
    other = await organization(async_session)
    provider = await account(db_session, org, "sample")
    byok = {**pipeline(provider), "embeddings": selection(provider)}
    with pytest.raises(ModelCatalogNotFound):
        await db_session.initialize_workspace_services(other, byok)
    assert (
        await get_resolved_ai_model_configuration(organization_id=other)
    ).source == "empty"
    await db_session.initialize_workspace_services(org, byok)
    with pytest.raises(ModelCatalogConflict):
        await db_session.initialize_workspace_services(org, pipeline(provider, "echo"))
    effective = await get_resolved_ai_model_configuration(organization_id=org)
    assert effective.effective.embeddings.api_key == "sample"
    workflow = await db_session.create_workflow("BYOK", {}, None, org)
    assert workflow.workflow_configurations[BINDING]["embeddings"] == byok["embeddings"]


async def test_archiving_unused_legacy_provider_still_protects_live_agents(
    db_session, async_session
):
    from api.db.model_connection_client import ModelCatalogConflict

    org = await organization(async_session)
    provider = await account(db_session, org, "live")
    old = await account(db_session, org, "unused")
    archived = await db_session.create_named_model_configuration(
        org, name="Old", configuration=pipeline(old)
    )
    current = await db_session.create_named_model_configuration(
        org, name="Live", configuration=pipeline(provider)
    )
    settings = {BINDING: {"model_configuration_uuid": current.uuid}}
    await legacy_rows(async_session, org, settings, [("published", settings)])
    with pytest.raises(ModelCatalogConflict, match="model configuration"):
        await db_session.archive_provider_connection(org, old.uuid)
    await db_session.migrate_inline_models(org, action="apply")
    with pytest.raises(ModelCatalogConflict):
        await db_session.archive_provider_connection(org, provider.uuid)
    await db_session.archive_provider_connection(org, old.uuid)
    assert await db_session.get_provider_connection(org, old.uuid) is None
    assert (
        await db_session.get_named_model_configuration(org, archived.uuid) is not None
    )


async def test_direct_upgrade_does_not_resurrect_a_retired_credential(
    db_session, async_session
):
    org = await organization(async_session)
    await seed(db_session, org, pipeline(await account(db_session, org, "current")))
    legacy = {
        "model_configuration_review_required": True,
        "model_configuration_v2_override": {"dograh": {"api_key": "retired"}},
    }
    workflow, (version,) = await legacy_rows(
        async_session, org, {}, [("archived", legacy)]
    )
    assert await db_session.migrate_inline_models(org, action="apply") == {
        "legacy_unresolved": 1,
        "converted": 1,
    }
    assert version.workflow_configurations == legacy
    ledger = await async_session.get(InlineModelMigrationModel, org)
    assert "retired" not in str(ledger.journal) + str(ledger.issues)

    # Restoring old history for repair must not promote the workspace voice.
    from api.services.workflow.duplicate import duplicate_workflow

    draft = await db_session.revert_to_version(workflow.id, version.id)
    with pytest.raises(ValueError, match="before saving"):
        await db_session.save_workflow_draft(
            workflow.id, workflow_configurations={"dictionary": "edit"}
        )
    with pytest.raises(ValueError, match="before publishing"):
        await db_session.publish_workflow_draft(workflow.id)
    with pytest.raises(ValueError, match="before duplicating"):
        await duplicate_workflow(workflow.id, org, 1)
    assert draft.workflow_configurations == {
        "model_configuration_review_required": True
    }
    from fastapi import HTTPException

    from api.services.configuration.run_model_configuration import (
        get_workflow_model_override,
    )

    with pytest.raises(HTTPException, match="Choose providers"):
        get_workflow_model_override(draft.workflow_configurations)
    replacement = workflow.workflow_configurations[BINDING]
    await db_session.save_workflow_draft(
        workflow.id, workflow_configurations={BINDING: replacement}
    )
    published = await db_session.publish_workflow_draft(workflow.id)
    assert published.workflow_configurations == {BINDING: replacement}
    assert version.workflow_configurations == legacy


async def test_existing_v3_inheritance_ignores_retired_audit_data(
    db_session, async_session
):
    org = await organization(async_session)
    provider = await account(db_session, org, "current")
    await seed(db_session, org, pipeline(provider, "echo"))
    legacy = {"model_configuration_v2_override": {"dograh": {"api_key": "retired"}}}
    _, (release,) = await legacy_rows(
        async_session, org, legacy, [("published", legacy)]
    )
    assert await db_session.migrate_inline_models(org, action="apply") == {
        "converted": 2
    }
    binding = release.workflow_configurations[BINDING]
    assert binding["tts"] == selection(provider, voice="echo")
    ledger = await async_session.get(InlineModelMigrationModel, org)
    assert "retired" not in str(binding) + str(ledger.journal)
    assert await db_session.migrate_inline_models(org, action="undo") == {"restored": 2}
    assert release.workflow_configurations == legacy
