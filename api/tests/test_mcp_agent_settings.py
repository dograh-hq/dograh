"""Agent settings tools against the test database.

get_agent_settings, list_voices_and_models and update_agent_settings read and
write the same `workflow_configurations` document and model catalog the
settings form does, so these tests seed real catalog rows and assert on what
ends up stored.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastmcp import Client

from api.db.models import OrganizationModel, UserModel
from api.mcp_server.auth import builder_mcp_user
from api.mcp_server.server import mcp
from api.mcp_server.tools.agent_settings import (
    get_agent_settings,
    list_voices_and_models,
    update_agent_settings,
)
from api.schemas.voices import VoiceInfo, VoicesResponse
from api.services.configuration.registry import OPENAI_DEFAULT_MODEL
from api.services.workflow import agent_settings as service

GRAPH = {
    "nodes": [
        {"id": "1", "type": "startCall", "data": {"name": "Start", "prompt": "Hi"}},
        {"id": "2", "type": "endCall", "data": {"name": "End", "prompt": "Bye"}},
    ],
    "edges": [{"id": "e1", "source": "1", "target": "2", "data": {"label": "End"}}],
}
SECRETS = ("sk-openai-secret", "el-secret", "sk-foreign-secret")
ELEVEN_VOICE = "21m00Tcm4TlvDq8ikWAM"


def selection(connection, **settings):
    return {"provider_connection_uuid": connection.uuid, "settings": settings}


@pytest.fixture
async def world(db_session, async_session):
    organizations = []
    for name in ("settings-one", "settings-two"):
        organization = OrganizationModel(provider_id=f"org-{name}")
        async_session.add(organization)
        await async_session.flush()
        user = UserModel(
            provider_id=f"user-{name}", selected_organization_id=organization.id
        )
        async_session.add(user)
        await async_session.flush()
        organizations.append((organization, user))
    (org, user), (other_org, other_user) = organizations

    openai = await db_session.create_provider_connection(
        org.id,
        name="OpenAI main",
        provider="openai",
        credentials={"api_key": "sk-openai-secret"},
        connection_settings={},
    )
    eleven = await db_session.create_provider_connection(
        org.id,
        name="ElevenLabs",
        provider="elevenlabs",
        credentials={"api_key": "el-secret"},
        connection_settings={},
    )
    foreign_connection = await db_session.create_provider_connection(
        other_org.id,
        name="Their OpenAI",
        provider="openai",
        credentials={"api_key": "sk-foreign-secret"},
        connection_settings={},
    )
    house = await db_session.create_named_model_configuration(
        org.id,
        name="House stack",
        configuration={
            "version": 3,
            "mode": "pipeline",
            "llm": selection(openai, model="gpt-4.1"),
            "tts": selection(openai, voice="alloy"),
            "stt": selection(openai),
        },
    )
    eleven_voice = await db_session.create_named_model_configuration(
        org.id,
        name="Eleven voice",
        configuration={
            "version": 3,
            "mode": "pipeline",
            "llm": selection(openai, model="gpt-4.1-mini"),
            "tts": selection(eleven, voice=ELEVEN_VOICE),
            "stt": selection(openai),
        },
    )
    await db_session.set_default_named_model_configuration(org.id, house.uuid)

    workflow = await db_session.create_workflow(
        name="Support agent",
        workflow_definition=GRAPH,
        user_id=user.id,
        organization_id=org.id,
    )
    foreign_workflow = await db_session.create_workflow(
        name="Foreign agent",
        workflow_definition=GRAPH,
        user_id=other_user.id,
        organization_id=other_org.id,
    )
    return SimpleNamespace(
        org=org,
        user=user,
        other_org=other_org,
        other_user=other_user,
        openai=openai,
        eleven=eleven,
        foreign_connection=foreign_connection,
        house=house,
        eleven_voice=eleven_voice,
        workflow=workflow,
        foreign_workflow=foreign_workflow,
    )


@pytest.fixture
def as_user(monkeypatch):
    def authenticate(user):
        monkeypatch.setattr(
            "api.mcp_server.tools.agent_settings.authenticate_mcp_request",
            AsyncMock(return_value=user),
        )

    return authenticate


def by_field(result):
    return {item["field"]: item for item in result["settings"]}


def initial_settings(world):
    spec = {
        key: value
        for key, value in world.house.configuration.items()
        if key != "version"
    }
    return {
        "model_configuration_override": {
            **spec,
            "embeddings": None,
            "llm_fallback": {"rules": []},
        }
    }


async def stored_configurations(db_session, workflow_id):
    draft = await db_session.get_draft_version(workflow_id)
    return draft.workflow_configurations if draft else None


# ---------------------------------------------------------------------------
# get_agent_settings
# ---------------------------------------------------------------------------


async def test_settings_are_flat_fields_with_source_and_editability(world, as_user):
    as_user(world.user)

    result = await get_agent_settings(workflow_id=world.workflow.id)

    assert result["workflow_id"] == world.workflow.id
    assert result["version"] == "published"
    assert result["version_number"] == 1
    fields = by_field(result)
    for item in result["settings"]:
        assert {"field", "label", "value", "source", "editable"} <= set(item)

    assert "model_configuration" not in fields
    assert fields["mode"]["value"] == "pipeline"
    assert fields["mode"]["editable"] is False
    assert fields["llm.model"]["value"] == "gpt-4.1"
    assert fields["llm.model"]["label"] == "LLM: Model"
    assert fields["llm.model"]["source"] == "agent"
    assert fields["tts.voice"]["value"] == "alloy"
    assert fields["tts.voice"]["editable"] is True
    assert fields["tts.connection"]["value"] == {
        "uuid": world.openai.uuid,
        "name": "OpenAI main",
        "provider": "openai",
    }
    assert fields["stt.language"]["label"] == "Transcriber (STT): Language"

    assert fields["max_call_duration"] == {
        "field": "max_call_duration",
        "label": "Maximum call duration (seconds)",
        "value": 300,
        "source": "platform default",
        "editable": True,
        "greater_than": 0,
        "max": 1200,
    }
    assert fields["turn_stop_strategy"]["options"] == ["transcription", "turn_analyzer"]
    assert fields["ambient_noise_configuration.enabled"]["value"] is False
    assert not any("organisation default" in note for note in result["notes"])


async def test_settings_never_expose_credentials_or_connection_endpoints(
    world, as_user
):
    as_user(world.user)

    rendered = str(await get_agent_settings(workflow_id=world.workflow.id))

    for secret in SECRETS:
        assert secret not in rendered
    assert "api_key" not in rendered
    assert "base_url" not in rendered


async def test_settings_for_another_organisations_agent_are_not_found(world, as_user):
    as_user(world.user)

    with pytest.raises(HTTPException) as error:
        await get_agent_settings(workflow_id=world.foreign_workflow.id)

    assert error.value.status_code == 404
    assert error.value.detail == f"Agent {world.foreign_workflow.id} not found"


async def test_unconfigured_organisation_still_reports_call_settings(world, as_user):
    as_user(world.other_user)

    result = await get_agent_settings(workflow_id=world.foreign_workflow.id)

    fields = by_field(result)
    assert "llm.model" not in fields
    assert "model_configuration" not in fields
    assert fields["max_call_duration"]["value"] == 300
    assert any("No usable model configuration" in note for note in result["notes"])


# ---------------------------------------------------------------------------
# update_agent_settings
# ---------------------------------------------------------------------------


async def test_dry_run_reports_changes_and_saves_nothing(world, as_user, db_session):
    as_user(world.user)

    result = await update_agent_settings(
        workflow_id=world.workflow.id,
        changes={"tts.voice": "nova", "max_call_duration": 600},
        dry_run=True,
    )

    assert result["valid"] is True
    assert set(result) == {"valid", "changes", "warnings"}
    assert {item["field"]: item for item in result["changes"]} == {
        "tts.voice": {
            "field": "tts.voice",
            "label": "Voice (TTS): Voice",
            "from": "alloy",
            "to": "nova",
        },
        "max_call_duration": {
            "field": "max_call_duration",
            "label": "Maximum call duration (seconds)",
            "from": 300,
            "to": 600,
        },
    }
    assert service.DRAFT_NOTICE in result["warnings"]
    assert not any("shared model" in warning for warning in result["warnings"])
    assert await stored_configurations(db_session, world.workflow.id) is None
    fields = by_field(await get_agent_settings(workflow_id=world.workflow.id))
    assert fields["tts.voice"]["value"] == "alloy"
    assert fields["max_call_duration"]["value"] == 300


async def test_apply_saves_a_draft_through_the_existing_path(
    world, as_user, db_session
):
    as_user(world.user)
    changes = {"tts.voice": "nova", "max_call_duration": 600}
    preview = await update_agent_settings(
        workflow_id=world.workflow.id, changes=changes, dry_run=True
    )

    result = await update_agent_settings(workflow_id=world.workflow.id, changes=changes)

    assert result["updated"] is True
    assert result["changes"] == preview["changes"]
    saved = await stored_configurations(db_session, world.workflow.id)
    assert saved["max_call_duration"] == 600
    assert saved["model_configuration_override"]["tts"] == selection(
        world.openai, voice="nova"
    )
    assert "model_configuration_uuid" not in saved["model_configuration_override"]
    workflow = await db_session.get_workflow(
        world.workflow.id, organization_id=world.org.id
    )
    # The published version live calls run on is untouched.
    assert workflow.released_definition.workflow_configurations[
        "model_configuration_override"
    ]["tts"] == selection(world.openai, voice="alloy")

    after = await get_agent_settings(workflow_id=world.workflow.id)
    fields = by_field(after)
    assert after["version"] == "draft"
    assert fields["tts.voice"]["value"] == "nova"
    assert fields["tts.voice"]["source"] == "agent"
    assert fields["tts.model"]["source"] == "agent"
    assert fields["max_call_duration"] == {
        "field": "max_call_duration",
        "label": "Maximum call duration (seconds)",
        "value": 600,
        "source": "agent",
        "editable": True,
        "greater_than": 0,
        "max": 1200,
    }
    assert "model_configuration" not in fields


async def test_service_functions_match_the_tool_for_the_builder(world, db_session):
    changes = {"dictionary": "Dograh, Acme"}

    preview = await service.preview_agent_settings_update(
        organization_id=world.org.id, workflow_id=world.workflow.id, changes=changes
    )
    assert preview["valid"] is True
    assert [item["field"] for item in preview["changes"]] == ["dictionary"]
    assert await stored_configurations(db_session, world.workflow.id) is None

    applied = await service.apply_agent_settings_update(
        organization_id=world.org.id, workflow_id=world.workflow.id, changes=changes
    )
    assert applied["updated"] is True
    assert applied["changes"] == preview["changes"]
    assert await stored_configurations(db_session, world.workflow.id) == {
        **initial_settings(world),
        "dictionary": "Dograh, Acme",
    }


async def test_updates_keep_settings_the_form_owns(world, as_user, db_session):
    as_user(world.user)
    await db_session.save_workflow_draft(
        workflow_id=world.workflow.id,
        workflow_configurations={
            "voicemail_detection": {"enabled": True, "use_workflow_llm": True},
            "call_dispositions": [{"code": "sold", "description": "Bought it."}],
            "max_user_idle_timeout": 15.0,
        },
    )

    await update_agent_settings(
        workflow_id=world.workflow.id,
        changes={"ambient_noise_configuration.volume": 0.5},
    )

    assert await stored_configurations(db_session, world.workflow.id) == {
        **initial_settings(world),
        "voicemail_detection": {"enabled": True, "use_workflow_llm": True},
        "call_dispositions": [{"code": "sold", "description": "Bought it."}],
        "max_user_idle_timeout": 15.0,
        "ambient_noise_configuration": {"volume": 0.5},
    }


async def test_a_change_is_refused_when_the_settings_were_saved_meanwhile(
    world, as_user, db_session, monkeypatch
):
    as_user(world.user)
    await db_session.save_workflow_draft(
        workflow_id=world.workflow.id,
        workflow_configurations={"max_user_idle_timeout": 15.0},
    )
    policy = service.apply_external_pbx_mapping_policy

    async def teammate_saves_first(document, **kwargs):
        # Runs between reading the settings and saving the change.
        await db_session.save_workflow_draft(
            workflow_id=world.workflow.id,
            workflow_configurations={"max_user_idle_timeout": 40.0},
        )
        return await policy(document, **kwargs)

    monkeypatch.setattr(
        service, "apply_external_pbx_mapping_policy", teammate_saves_first
    )
    with pytest.raises(HTTPException) as refused:
        await service.apply_agent_settings_update(
            organization_id=world.org.id,
            workflow_id=world.workflow.id,
            changes={"ambient_noise_configuration.volume": 0.5},
        )
    assert refused.value.status_code == 409
    assert "changed since they were read" in refused.value.detail
    # The teammate's save is what is stored, untouched.
    assert await stored_configurations(db_session, world.workflow.id) == {
        **initial_settings(world),
        "max_user_idle_timeout": 40.0,
    }


async def test_a_change_is_refused_when_other_settings_were_published_meanwhile(
    world, as_user, db_session, monkeypatch
):
    # The agent has no draft, so the change is built from the published
    # version and would start a new draft.
    assert await db_session.get_draft_version(world.workflow.id) is None
    policy = service.apply_external_pbx_mapping_policy

    async def teammate_publishes_first(document, **kwargs):
        await db_session.save_workflow_draft(
            workflow_id=world.workflow.id,
            workflow_configurations={"max_user_idle_timeout": 40.0},
        )
        await db_session.publish_workflow_draft(world.workflow.id)
        return await policy(document, **kwargs)

    monkeypatch.setattr(
        service, "apply_external_pbx_mapping_policy", teammate_publishes_first
    )
    with pytest.raises(HTTPException) as refused:
        await service.apply_agent_settings_update(
            organization_id=world.org.id,
            workflow_id=world.workflow.id,
            changes={"ambient_noise_configuration.volume": 0.5},
        )
    assert refused.value.status_code == 409
    # No draft was laid over what the teammate published.
    assert await db_session.get_draft_version(world.workflow.id) is None
    workflow = await db_session.get_workflow(
        world.workflow.id, organization_id=world.org.id
    )
    assert workflow.released_definition.workflow_configurations == {
        **initial_settings(world),
        "max_user_idle_timeout": 40.0,
    }


async def test_an_approved_change_is_saved_on_top_of_an_unrelated_one(
    world, as_user, db_session
):
    as_user(world.user)
    changes = {"tts.connection": "ElevenLabs"}
    shown = (
        await update_agent_settings(
            workflow_id=world.workflow.id, changes=changes, dry_run=True
        )
    )["changes"]
    # While the preview is being read, a teammate changes settings it is not
    # about. It still does exactly what it showed.
    await update_agent_settings(
        workflow_id=world.workflow.id,
        changes={"max_call_duration": 450, "llm.model": "gpt-4.1-mini"},
    )

    saved = await update_agent_settings(
        workflow_id=world.workflow.id, changes=changes, expected_changes=shown
    )

    assert saved["updated"] is True and saved["changes"] == shown
    stored = await stored_configurations(db_session, world.workflow.id)
    assert stored["max_call_duration"] == 450
    override = stored["model_configuration_override"]
    assert override["llm"]["settings"] == {"model": "gpt-4.1-mini"}
    assert override["tts"]["provider_connection_uuid"] == world.eleven.uuid


async def test_an_approved_change_is_refused_when_it_would_now_do_something_else(
    world, as_user, db_session
):
    as_user(world.user)
    changes = {"tts.connection": "ElevenLabs"}
    shown = (
        await update_agent_settings(
            workflow_id=world.workflow.id, changes=changes, dry_run=True
        )
    )["changes"]
    assert {"alloy"} == {c["from"] for c in shown if c["field"] == "tts.voice"}
    # A teammate picks another voice. Switching provider would now replace
    # that voice, which the preview never showed.
    await update_agent_settings(
        workflow_id=world.workflow.id, changes={"tts.voice": "nova"}
    )
    stored = await stored_configurations(db_session, world.workflow.id)

    with pytest.raises(HTTPException) as refused:
        await update_agent_settings(
            workflow_id=world.workflow.id, changes=changes, expected_changes=shown
        )

    assert refused.value.status_code == 409
    assert "Nothing was saved" in refused.value.detail
    assert await stored_configurations(db_session, world.workflow.id) == stored
    # Without a preview to hold it to, the same save goes through.
    saved = await update_agent_settings(workflow_id=world.workflow.id, changes=changes)
    assert saved["updated"] is True

    # A change that is already in place needs no save and is not an error.
    again = await update_agent_settings(
        workflow_id=world.workflow.id, changes=changes, expected_changes=shown
    )
    assert again["updated"] is False


async def test_switching_provider_resets_that_services_settings(
    world, as_user, db_session
):
    as_user(world.user)
    changes = {
        "tts.connection": "ElevenLabs",
        "tts.voice": ELEVEN_VOICE,
        "tts.speed": 1.1,
    }

    preview = await update_agent_settings(
        workflow_id=world.workflow.id, changes=changes, dry_run=True
    )
    result = await update_agent_settings(workflow_id=world.workflow.id, changes=changes)

    changed = {item["field"]: item for item in preview["changes"]}
    assert changed["tts.connection"]["from"]["provider"] == "openai"
    assert changed["tts.connection"]["to"] == {
        "uuid": world.eleven.uuid,
        "name": "ElevenLabs",
        "provider": "elevenlabs",
    }
    assert changed["tts.voice"]["to"] == ELEVEN_VOICE
    assert changed["tts.speed"] == {
        "field": "tts.speed",
        "label": "Voice (TTS): Speed",
        "from": None,
        "to": 1.1,
    }
    # A side effect the caller did not ask for is still reported.
    assert changed["tts.model"]["from"] == "gpt-4o-mini-tts"
    assert changed["tts.model"]["to"] == "eleven_flash_v2_5"
    assert any("resets the other tts settings" in w for w in preview["warnings"])
    assert result["updated"] is True
    assert await stored_configurations(db_session, world.workflow.id) == {
        **initial_settings(world),
        "model_configuration_override": {
            **initial_settings(world)["model_configuration_override"],
            "tts": {
                "provider_connection_uuid": world.eleven.uuid,
                "settings": {"voice": ELEVEN_VOICE, "speed": 1.1},
            },
        },
    }
    fields = by_field(await get_agent_settings(workflow_id=world.workflow.id))
    assert fields["tts.connection"]["source"] == "agent"
    assert fields["llm.model"]["source"] == "agent"


async def test_unresolved_upgrade_requires_an_explicit_valid_provider_to_repair(
    world, as_user, db_session, async_session
):
    as_user(world.user)
    workflow_id = world.workflow.id
    draft = await db_session.save_workflow_draft(workflow_id)
    unresolved = {
        "model_configuration_review_required": True,
        "model_configuration_v2_override": {"dograh": {"api_key": "retired-key"}},
        "model_overrides": {"tts": {"voice": "retired-voice"}},
        "dictionary": "Dograh",
    }
    draft.workflow_configurations = unresolved
    await async_session.flush()

    before = await get_agent_settings(workflow_id=workflow_id)
    assert "tts.connection" not in by_field(before)
    assert "retired-key" not in str(before)
    for invalid in (
        {"max_call_duration": 600},
        {"tts.voice": "nova"},
        {"tts.connection": world.foreign_connection.uuid},
        {"tts.connection": world.openai.uuid, "tts.speed": -1},
    ):
        with pytest.raises(HTTPException) as error:
            await update_agent_settings(workflow_id=workflow_id, changes=invalid)
        assert error.value.status_code == 422
        assert await stored_configurations(db_session, workflow_id) == unresolved

    changes = {"tts.connection": world.eleven.uuid, "tts.voice": ELEVEN_VOICE}
    preview = await update_agent_settings(
        workflow_id=workflow_id, changes=changes, dry_run=True
    )
    assert await stored_configurations(db_session, workflow_id) == unresolved
    assert "retired-key" not in str(preview)
    result = await update_agent_settings(
        workflow_id=workflow_id, changes=changes, expected_changes=preview["changes"]
    )
    assert result["updated"] is True
    # The planner only changes TTS. The draft writer also copies inherited
    # services inline, so verify the persisted row independently of the plan.
    await async_session.refresh(draft, ["workflow_configurations"])
    saved = draft.workflow_configurations
    assert set(saved) == {"dictionary", "model_configuration_override"}
    assert saved["dictionary"] == "Dograh"
    assert saved["model_configuration_override"]["mode"] == "pipeline"
    assert saved["model_configuration_override"]["tts"] == selection(
        world.eleven, voice=ELEVEN_VOICE
    )
    assert saved["model_configuration_override"]["llm"] == selection(
        world.openai, model="gpt-4.1"
    )


async def test_repair_without_workspace_defaults_requires_a_complete_mode(
    world, as_user, db_session, async_session
):
    as_user(world.other_user)
    workflow_id = world.foreign_workflow.id
    draft = await db_session.save_workflow_draft(workflow_id)
    draft.workflow_configurations = {"model_configuration_review_required": True}
    await async_session.flush()
    account = world.foreign_connection.uuid
    changes = {"realtime.connection": account, "llm.connection": account}
    for invalid in (
        {"realtime.connection": account},
        {**changes, "stt.connection": account},
    ):
        with pytest.raises(HTTPException) as error:
            await update_agent_settings(workflow_id=workflow_id, changes=invalid)
        assert error.value.status_code == 422
        assert await stored_configurations(db_session, workflow_id) == {
            "model_configuration_review_required": True
        }
    await update_agent_settings(workflow_id=workflow_id, changes=changes)
    # Saving expands the sparse repair into a self-contained inline document,
    # including empty service settings and explicit opt-outs.
    await async_session.refresh(draft, ["workflow_configurations"])
    assert set(draft.workflow_configurations) == {"model_configuration_override"}
    assert draft.workflow_configurations["model_configuration_override"] == {
        "mode": "realtime",
        "realtime": selection(world.foreign_connection),
        "llm": selection(world.foreign_connection),
        "embeddings": None,
        "llm_fallback": {"rules": []},
    }


async def test_settings_cannot_reintroduce_a_shared_binding(world, as_user, db_session):
    as_user(world.user)
    for name in ("Eleven voice", "default"):
        with pytest.raises(HTTPException) as exc:
            await update_agent_settings(
                workflow_id=world.workflow.id, changes={"model_configuration": name}
            )
        assert exc.value.status_code == 422
    assert await stored_configurations(db_session, world.workflow.id) is None


async def test_an_unchanged_value_is_reported_and_not_saved(world, as_user, db_session):
    as_user(world.user)
    changes = {"tts.voice": "alloy", "max_call_duration": 300}

    preview = await update_agent_settings(
        workflow_id=world.workflow.id, changes=changes, dry_run=True
    )
    result = await update_agent_settings(workflow_id=world.workflow.id, changes=changes)

    assert preview == {
        "valid": True,
        "changes": [],
        "warnings": [
            "tts.voice is already 'alloy'; nothing to change.",
            "max_call_duration is already 300; nothing to change.",
        ],
    }
    assert result["updated"] is False
    assert result["changes"] == []
    assert await stored_configurations(db_session, world.workflow.id) is None


@pytest.mark.parametrize(
    "changes, expected",
    [
        (
            {"tts.pitch": 2},
            [
                "Unknown field 'tts.pitch' for provider 'openai'",
                "Editable tts fields: tts.connection, tts.model, tts.voice",
            ],
        ),
        (
            {"voice": "nova"},
            ["Unknown field 'voice'", "Editable fields:", "tts.voice", "llm.model"],
        ),
        (
            {"realtime.voice": "alloy"},
            ["Unknown field 'realtime.voice'", "no Realtime model service"],
        ),
        ({"mode": "realtime"}, ["Field 'mode' cannot be changed"]),
        ({"embeddings.model": "x"}, ["Field 'embeddings.model' cannot be changed"]),
        (
            {"max_call_duration": 5000},
            ["max_call_duration", "must be greater than 0 and at most 1200"],
        ),
        (
            {"turn_stop_strategy": "telepathy"},
            ["turn_stop_strategy", "allowed values: 'transcription', 'turn_analyzer'"],
        ),
        (
            {"llm.temperature": -1},
            ["Invalid value for llm.temperature", "must be at least 0"],
        ),
        (
            {"model_configuration": "Nope"},
            [
                "Unknown field 'model_configuration'",
            ],
        ),
        (
            {"tts.connection": "Cartesia"},
            [
                "Invalid value for tts.connection",
                "Allowed values: 'OpenAI main' (openai",
                "'ElevenLabs' (elevenlabs",
            ],
        ),
        ({}, ["changes must be a non-empty object"]),
    ],
)
async def test_rejected_changes_name_the_field_and_what_it_accepts(
    world, as_user, db_session, changes, expected
):
    as_user(world.user)

    for dry_run in (True, False):
        with pytest.raises(HTTPException) as error:
            await update_agent_settings(
                workflow_id=world.workflow.id, changes=changes, dry_run=dry_run
            )
        assert error.value.status_code == 422
        for fragment in expected:
            assert fragment in error.value.detail

    assert await stored_configurations(db_session, world.workflow.id) is None


async def test_one_bad_change_saves_none_of_them(world, as_user, db_session):
    as_user(world.user)

    with pytest.raises(HTTPException):
        await update_agent_settings(
            workflow_id=world.workflow.id,
            changes={"max_call_duration": 600, "tts.pitch": 2},
        )

    assert await stored_configurations(db_session, world.workflow.id) is None


async def test_updates_cannot_reach_another_organisation(world, as_user, db_session):
    as_user(world.user)

    for dry_run in (True, False):
        with pytest.raises(HTTPException) as error:
            await update_agent_settings(
                workflow_id=world.foreign_workflow.id,
                changes={"max_call_duration": 600},
                dry_run=dry_run,
            )
        assert error.value.status_code == 404

    with pytest.raises(HTTPException) as error:
        await update_agent_settings(
            workflow_id=world.workflow.id,
            changes={"llm.connection": world.foreign_connection.uuid},
        )
    assert error.value.status_code == 422
    assert "Their OpenAI" not in error.value.detail
    assert await stored_configurations(db_session, world.foreign_workflow.id) is None
    assert await stored_configurations(db_session, world.workflow.id) is None


async def test_call_settings_can_change_before_models_are_set_up(
    world, as_user, db_session
):
    as_user(world.other_user)

    result = await update_agent_settings(
        workflow_id=world.foreign_workflow.id, changes={"max_call_duration": 900}
    )

    assert result["updated"] is True
    assert await stored_configurations(db_session, world.foreign_workflow.id) == {
        "max_call_duration": 900
    }


async def test_model_fields_need_a_model_configuration_first(world, as_user):
    as_user(world.other_user)

    with pytest.raises(HTTPException) as error:
        await update_agent_settings(
            workflow_id=world.foreign_workflow.id, changes={"tts.voice": "nova"}
        )

    assert error.value.status_code == 422
    assert "no model configuration resolves for this agent" in error.value.detail


async def test_settings_tools_refuse_a_user_without_an_organisation(world, as_user):
    as_user(SimpleNamespace(id=world.user.id, selected_organization_id=None))

    for tool in (
        lambda: get_agent_settings(workflow_id=world.workflow.id),
        lambda: list_voices_and_models(),
        lambda: update_agent_settings(
            workflow_id=world.workflow.id, changes={"max_call_duration": 600}
        ),
    ):
        with pytest.raises(HTTPException) as error:
            await tool()
        assert error.value.status_code == 403


# ---------------------------------------------------------------------------
# list_voices_and_models
# ---------------------------------------------------------------------------


async def test_listing_covers_only_connected_providers(world, as_user):
    as_user(world.user)

    result = await list_voices_and_models()

    providers = {(item["kind"], item["provider"]): item for item in result["providers"]}
    assert set(providers) == {
        ("llm", "openai"),
        ("tts", "openai"),
        ("tts", "elevenlabs"),
        ("stt", "openai"),
        ("stt", "elevenlabs"),
    }
    assert providers[("llm", "openai")]["name"] == "OpenAI"
    assert providers[("llm", "openai")]["connections"] == [
        {"uuid": world.openai.uuid, "name": "OpenAI main"}
    ]
    assert providers[("llm", "openai")]["default_model"] == OPENAI_DEFAULT_MODEL
    assert providers[("stt", "openai")]["languages"]
    models = {
        (item["kind"], item["provider"], item["model"]) for item in result["models"]
    }
    assert ("llm", "openai", OPENAI_DEFAULT_MODEL) in models
    assert ("tts", "elevenlabs", "eleven_flash_v2_5") in models
    assert {
        "kind": "llm",
        "provider": "openai",
        "model": OPENAI_DEFAULT_MODEL,
        "is_default": True,
    } in (result["models"])
    assert result["voices"] == []
    assert any('kind="voice"' in note for note in result["notes"])
    for secret in SECRETS:
        assert secret not in str(result)


async def test_listing_filters_by_kind_provider_query_and_limit(world, as_user):
    as_user(world.user)

    llm = await list_voices_and_models(kind="llm", query="LUNA")
    eleven = await list_voices_and_models(kind="tts", provider="ElevenLabs")
    capped = await list_voices_and_models(kind="tts", limit=2)
    missing = await list_voices_and_models(kind="llm", provider="groq")

    assert {item["kind"] for item in llm["providers"]} == {"llm"}
    assert llm["models"] and all("luna" in item["model"] for item in llm["models"])
    assert [item["provider"] for item in eleven["providers"]] == ["elevenlabs"]
    assert {item["provider"] for item in eleven["models"]} == {"elevenlabs"}
    assert len(capped["models"]) == 2
    assert any("Showing 2 of" in note for note in capped["notes"])
    assert missing["providers"] == []
    assert any("matches 'groq'" in note for note in missing["notes"])


async def test_voices_come_from_the_saved_connection_or_a_note(
    world, as_user, monkeypatch
):
    as_user(world.user)
    catalog = AsyncMock(
        return_value=VoicesResponse(
            provider="elevenlabs",
            voices=[
                VoiceInfo(
                    voice_id=ELEVEN_VOICE,
                    name="Rachel",
                    gender="female",
                    language="en",
                    accent="american",
                    preview_url="https://cdn.example.com/rachel.mp3",
                )
            ],
        )
    )
    monkeypatch.setattr(service, "get_connection_voices", catalog)

    result = await list_voices_and_models(kind="voice", query="rach")

    assert result["voices"] == [
        {
            "provider": "elevenlabs",
            "voice_id": ELEVEN_VOICE,
            "name": "Rachel",
            "language": "en",
            "gender": "female",
            "accent": "american",
        }
    ]
    assert result["models"] == []
    assert {item["provider"] for item in result["providers"]} == {
        "openai",
        "elevenlabs",
    }
    catalog.assert_awaited_once_with(
        "elevenlabs", world.org.id, world.eleven.uuid, q="rach"
    )
    # OpenAI lists no voices in the registry and has no catalog call.
    assert any(
        "OpenAI voices cannot be listed here" in note for note in result["notes"]
    )


async def test_a_failing_voice_catalog_becomes_a_note(world, as_user, monkeypatch):
    as_user(world.user)
    monkeypatch.setattr(
        service,
        "get_connection_voices",
        AsyncMock(
            side_effect=HTTPException(
                400, "ElevenLabs could not list voices. Check the connection's API key."
            )
        ),
    )

    result = await list_voices_and_models(kind="voice", provider="elevenlabs")

    assert result["voices"] == []
    assert result["notes"] == [
        "Could not list ElevenLabs voices: ElevenLabs could not list voices. "
        "Check the connection's API key."
    ]


async def test_listing_rejects_an_unknown_kind_and_is_organisation_scoped(
    world, as_user
):
    as_user(world.user)
    with pytest.raises(HTTPException) as error:
        await list_voices_and_models(kind="embeddings")
    assert error.value.status_code == 422
    assert "['llm', 'tts', 'stt', 'voice']" in error.value.detail

    as_user(world.other_user)
    foreign = await list_voices_and_models(kind="tts")
    assert [item["provider"] for item in foreign["providers"]] == ["openai"]
    assert foreign["providers"][0]["connections"] == [
        {"uuid": world.foreign_connection.uuid, "name": "Their OpenAI"}
    ]


# ---------------------------------------------------------------------------
# Through the in-process MCP client the builder uses
# ---------------------------------------------------------------------------


async def test_tools_are_registered_and_callable_through_the_mcp_client(
    world, db_session
):
    token = builder_mcp_user.set(world.user)
    try:
        async with Client(mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
            assert set(tools["get_agent_settings"].input_schema["properties"]) == {
                "workflow_id"
            }
            assert set(tools["list_voices_and_models"].input_schema["properties"]) == {
                "kind",
                "provider",
                "query",
                "limit",
            }
            assert not tools["list_voices_and_models"].input_schema.get("required")
            update = tools["update_agent_settings"]
            assert set(update.input_schema["properties"]) == {
                "workflow_id",
                "changes",
                "dry_run",
                "expected_changes",
            }
            assert update.input_schema["required"] == ["workflow_id", "changes"]
            assert tools["get_agent_settings"].annotations.read_only_hint is True
            assert tools["list_voices_and_models"].annotations.read_only_hint is True
            assert update.annotations.read_only_hint is False
            # FastMCP drops a docstring from its first "Heading:" block on,
            # so pin that the parts a model needs survive in the description.
            for source in (
                service.SOURCE_AGENT,
                service.SOURCE_ORGANISATION,
                service.SOURCE_SHARED,
                service.SOURCE_PLATFORM,
            ):
                assert f"`{source}`" in tools["get_agent_settings"].description
            assert '"valid": true' in update.description
            assert '"updated": bool' in update.description
            assert "voice_id" in tools["list_voices_and_models"].description
            assert "description" in update.input_schema["properties"]["changes"]

            preview = await client.call_tool(
                "update_agent_settings",
                {
                    "workflow_id": world.workflow.id,
                    "changes": {"max_call_duration": 450},
                    "dry_run": True,
                },
            )
            assert preview.data["valid"] is True
            assert await stored_configurations(db_session, world.workflow.id) is None

            saved = await client.call_tool(
                "update_agent_settings",
                {
                    "workflow_id": world.workflow.id,
                    "changes": {"max_call_duration": 450},
                },
            )
            assert saved.data["updated"] is True

            # A preview survives the trip to the client and back as the
            # changes the save is held to, whatever the values are.
            switch = {"tts.connection": "ElevenLabs", "tts.speed": 1.1}
            shown = await client.call_tool(
                "update_agent_settings",
                {"workflow_id": world.workflow.id, "changes": switch, "dry_run": True},
            )
            held = await client.call_tool(
                "update_agent_settings",
                {
                    "workflow_id": world.workflow.id,
                    "changes": switch,
                    "expected_changes": shown.data["changes"],
                },
            )
            assert held.data["updated"] is True

            settings = await client.call_tool(
                "get_agent_settings", {"workflow_id": world.workflow.id}
            )
            assert by_field(settings.data)["max_call_duration"]["value"] == 450

            rejected = await client.call_tool(
                "update_agent_settings",
                {"workflow_id": world.workflow.id, "changes": {"nope": 1}},
                raise_on_error=False,
            )
            assert rejected.is_error is True
    finally:
        builder_mcp_user.reset(token)
