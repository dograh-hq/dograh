"""Behavioral tests for catalog precedence, tenant isolation and credential pins."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from api.schemas.model_connections import (
    ModelConfigurationOverride,
    PreCallModelOverride,
)
from api.services.configuration import model_connections as service


def connection(provider="dograh", keys=None, **kwargs):
    return SimpleNamespace(
        uuid=str(uuid4()),
        provider=provider,
        credentials={"api_key": keys or "secret"},
        connection_settings={},
        revision=1,
        organization_id=1,
        is_active=True,
        **kwargs,
    )


def selection(row, **settings):
    return {"provider_connection_uuid": row.uuid, "settings": settings}


def pipeline(row):
    return {
        "version": 3,
        "mode": "pipeline",
        **{role: selection(row) for role in ("llm", "stt", "tts")},
    }


@pytest.fixture
def catalog(monkeypatch):
    rows = {}
    configurations = {}
    pointer = {"uuid": None}

    async def get_connection(org, uuid, active_only=True):
        row = rows.get(uuid)
        if row and row.organization_id == org and (row.is_active or not active_only):
            return row
        return None

    async def get_named(org, uuid):
        row = configurations.get(uuid)
        return row if row and row.organization_id == org else None

    async def get_default(org, key):
        return SimpleNamespace(value=pointer["uuid"]) if pointer["uuid"] else None

    monkeypatch.setattr(
        service.db_client,
        "get_provider_connection",
        AsyncMock(side_effect=get_connection),
    )
    monkeypatch.setattr(
        service.db_client,
        "get_named_model_configuration",
        AsyncMock(side_effect=get_named),
    )
    monkeypatch.setattr(
        service.db_client, "get_configuration", AsyncMock(side_effect=get_default)
    )

    def add(row, default=False, configuration=None):
        rows[row.uuid] = row
        if default or configuration:
            named = SimpleNamespace(
                uuid=str(uuid4()),
                organization_id=1,
                configuration=configuration or pipeline(row),
                revision=1,
            )
            configurations[named.uuid] = named
            if default:
                pointer["uuid"] = named.uuid
            return named
        return row

    return add


@pytest.mark.asyncio
async def test_four_layers_and_named_reset(catalog):
    dograh = connection()
    catalog(dograh, default=True)
    other = pipeline(dograh)
    other["llm"]["settings"] = {"temperature": 0.7}
    other["tts"]["settings"] = {"voice": "Bob"}
    named = catalog(dograh, configuration=other)
    result = await service.resolve_model_configuration(
        1,
        workflow_override={"llm": {"settings": {"temperature": 0.4}}},
        api_override={"model_configuration_uuid": named.uuid},
        pre_call_override={"tts": {"settings": {"voice": "Alice"}}},
    )
    assert result.effective.llm.temperature == 0.7
    assert result.effective.tts.voice == "Alice"
    assert [entry["source"] for entry in result.provenance] == [
        "organization",
        "workflow",
        "api",
        "pre_call",
    ]


@pytest.mark.asyncio
async def test_same_provider_connection_preserves_settings(catalog):
    dograh = connection()
    config = pipeline(dograh)
    config["llm"]["settings"] = {"temperature": 0.3, "model": "saved-tier"}
    catalog(dograh, default=True, configuration=config)
    second = catalog(connection())
    result = await service.resolve_model_configuration(
        1, api_override={"llm": {"provider_connection_uuid": second.uuid}}
    )
    assert result.effective.llm.temperature == 0.3
    assert result.effective.llm.model == "saved-tier"


@pytest.mark.asyncio
async def test_new_provider_drops_previous_provider_settings(catalog):
    dograh = connection()
    config = pipeline(dograh)
    config["llm"]["settings"] = {"temperature": 0.3, "model": "saved-tier"}
    catalog(dograh, default=True, configuration=config)
    google = catalog(connection("google"))
    result = await service.resolve_model_configuration(
        1,
        api_override={
            "llm": {
                "provider_connection_uuid": google.uuid,
                "settings": {"temperature": 0.8},
            }
        },
    )
    assert result.effective.llm.temperature == 0.8
    assert result.effective.llm.model != "saved-tier"
    assert result.effective.tts.provider == "dograh"


@pytest.mark.asyncio
async def test_null_temperature_and_embeddings_are_preserved(catalog):
    row = connection()
    config = pipeline(row)
    config["embeddings"] = selection(row)
    catalog(row, default=True, configuration=config)
    result = await service.resolve_model_configuration(
        1, api_override={"embeddings": None, "llm": {"settings": {"temperature": None}}}
    )
    assert result.effective.embeddings is None
    assert result.snapshot["services"]["llm"]["settings"]["temperature"] is None


@pytest.mark.parametrize(
    "patch",
    [
        {"llm": None},
        {"mode": None},
        {"model_configuration_uuid": None},
        {"tts": {"provider_connection_uuid": None}},
    ],
)
def test_null_required_reference_is_rejected(patch):
    with pytest.raises(ValidationError):
        ModelConfigurationOverride.model_validate(patch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings",
    [
        {"api_key": "must-not-leak"},
        {"base_url": "https://evil.example"},
        {"provider": "openai"},
        {"nonsense": 1},
    ],
)
async def test_override_cannot_change_secrets_connections_or_unknown_fields(
    catalog, settings
):
    catalog(connection(), default=True)
    with pytest.raises(HTTPException) as caught:
        await service.resolve_model_configuration(
            1, api_override={"llm": {"settings": settings}}
        )
    assert caught.value.status_code == 422
    assert "must-not-leak" not in str(caught.value)


@pytest.mark.asyncio
async def test_connection_reference_is_organization_scoped(catalog):
    catalog(connection(), default=True)
    outside = catalog(connection())
    outside.organization_id = 2
    with pytest.raises(HTTPException) as caught:
        await service.resolve_model_configuration(
            1, api_override={"llm": {"provider_connection_uuid": outside.uuid}}
        )
    assert caught.value.status_code == 404


@pytest.mark.asyncio
async def test_named_reference_is_organization_scoped(catalog):
    catalog(connection(), default=True)
    row = connection()
    named = catalog(row, configuration=pipeline(row))
    named.organization_id = 2
    with pytest.raises(HTTPException) as caught:
        await service.resolve_model_configuration(
            1, api_override={"model_configuration_uuid": named.uuid}
        )
    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    "suffix",
    ["?api_key=private-token", "?access_token=private-token", "#private-token"],
)
def test_connection_urls_cannot_store_credentials_in_public_settings(suffix):
    with pytest.raises(HTTPException) as caught:
        service.validate_provider_connection(
            "openai",
            {"api_key": "key"},
            {"base_url": "https://api.openai.com/v1" + suffix},
        )
    assert caught.value.status_code == 422
    assert "private-token" not in caught.value.detail


@pytest.mark.asyncio
async def test_masked_configuration_includes_fallback_without_credentials(catalog):
    from api.services.configuration.masking import mask_user_config

    primary = connection("openai")
    backup = catalog(connection("openai", keys="private-fallback-key"))
    config = pipeline(primary)
    config["llm_fallback"] = {"rules": [fallback_rule(backup)]}
    catalog(primary, default=True, configuration=config)
    resolved = await service.resolve_model_configuration(1)
    masked = mask_user_config(resolved.effective)
    assert masked["llm_fallback"]["rules"][0]["condition"] == {"type": "error"}
    assert "private-fallback-key" not in str(masked)
    assert masked["llm_fallback"]["rules"][0]["target"]["api_key"].endswith("-key")


@pytest.mark.asyncio
async def test_common_dograh_key_is_reused_on_hydration(catalog):
    one = connection(keys=["first", "shared"])
    two = catalog(connection(keys=["shared", "other"]))
    config = pipeline(one)
    config["tts"] = selection(two)
    catalog(one, default=True, configuration=config)
    result = await service.resolve_model_configuration(1)
    assert {
        result.effective.llm.api_key,
        result.effective.stt.api_key,
        result.effective.tts.api_key,
    } == {"shared"}
    assert "shared" not in str(result.snapshot)
    one.is_active = False
    hydrated = await service.hydrate_model_configuration_snapshot(1, result.snapshot)
    assert hydrated.llm.api_key == "shared"
    assert hydrated.tts.api_key == "shared"
    preview = service.public_snapshot(result.snapshot)
    assert "api_key_index" not in str(preview)


@pytest.mark.asyncio
async def test_hydration_uses_current_credentials_and_saved_model_settings(catalog):
    row = connection(keys="original")
    config = pipeline(row)
    config["llm"]["settings"] = {"temperature": 0.4}
    catalog(row, default=True, configuration=config)
    result = await service.resolve_model_configuration(1)
    row.credentials = {"api_key": "updated"}
    row.revision += 1
    hydrated = await service.hydrate_model_configuration_snapshot(1, result.snapshot)
    assert (
        hydrated.llm.api_key
        == hydrated.tts.api_key
        == hydrated.stt.api_key
        == "updated"
    )
    assert hydrated.llm.temperature == 0.4


@pytest.mark.asyncio
async def test_managed_model_and_language_hints_survive_overrides_and_snapshot(catalog):
    row = connection()
    config = pipeline(row)
    config["llm"]["settings"] = {"model": "fast"}
    config["stt"]["settings"] = {"language": "multi", "language_hints": ["en"]}
    named = catalog(row, default=True, configuration=config)
    result = await service.resolve_model_configuration(
        1,
        workflow_override={"model_configuration_uuid": named.uuid},
        api_override={
            "llm": {"settings": {"model": "zen"}},
            "stt": {"settings": {"language_hints": ["en", "es"]}},
        },
    )
    assert result.effective.llm.model == "zen"
    assert result.effective.stt.language_hints == ["en", "es"]
    hydrated = await service.hydrate_model_configuration_snapshot(1, result.snapshot)
    assert hydrated.llm.model == "zen"
    assert hydrated.stt.language == "multi"
    assert hydrated.stt.language_hints == ["en", "es"]

    cleared = await service.resolve_model_configuration(
        1, workflow_override={"stt": {"settings": {"language_hints": []}}}
    )
    assert cleared.effective.llm.model == "fast"
    assert cleared.effective.stt.language_hints == []


@pytest.mark.asyncio
async def test_disjoint_dograh_keys_are_rejected(catalog):
    one = connection(keys=["a", "b"])
    two = catalog(connection(keys=["c", "d"]))
    config = pipeline(one)
    config["tts"] = selection(two)
    catalog(one, default=True, configuration=config)
    with pytest.raises(HTTPException, match="share a service key"):
        await service.resolve_model_configuration(1)


@pytest.mark.asyncio
async def test_inactive_pipeline_services_do_not_affect_realtime_authorization(catalog):
    dograh = catalog(connection(keys="unrelated"))
    llm = catalog(connection("openai"))
    realtime = catalog(connection("openai_realtime"))
    config = {
        "mode": "realtime",
        "llm": selection(llm),
        "realtime": selection(realtime),
        "tts": selection(dograh),
    }
    result = await service.resolve_inline_model_configuration(1, config)
    assert result.effective.managed_service_version is None
    assert result.effective.tts is None
    assert set(result.snapshot["services"]) == {"llm", "realtime"}


@pytest.mark.asyncio
async def test_mode_setting_override_describes_a_configuration(catalog):
    text = catalog(connection("openai"))
    speech = catalog(connection("openai"))
    base = {
        "version": 3,
        "mode": "pipeline",
        "llm": selection(text, temperature=0.9),
        "stt": selection(speech),
        "tts": selection(speech, voice="Bob"),
    }
    catalog(text, default=True, configuration=base)
    realtime = catalog(connection("openai_realtime"))
    # The speech account was archived after the agent moved to realtime; the
    # agent never uses it, so resolution must not depend on it.
    speech.is_active = False

    resolved = await service.resolve_model_configuration(
        1,
        workflow_override={
            "mode": "realtime",
            "llm": selection(text),
            "realtime": selection(realtime, voice="cedar"),
        },
    )

    assert set(resolved.snapshot["services"]) == {"llm", "realtime"}
    assert resolved.effective.realtime.voice == "cedar"
    # Named with an account, the service's settings are taken as given.
    assert resolved.effective.llm.temperature != 0.9

    # Without the mode, a patch stays a tweak that merges into the base.
    speech.is_active = True
    merged = await service.resolve_model_configuration(
        1, workflow_override={"llm": {"settings": {"model": "gpt-4.1-mini"}}}
    )
    assert merged.effective.llm.temperature == 0.9
    assert merged.effective.llm.model == "gpt-4.1-mini"


@pytest.mark.asyncio
async def test_realtime_requires_text_llm(catalog):
    realtime = catalog(connection("openai_realtime"))
    with pytest.raises(HTTPException):
        await service.resolve_inline_model_configuration(
            1, {"mode": "realtime", "realtime": selection(realtime)}
        )


@pytest.mark.asyncio
async def test_tts_model_is_inferred_from_the_voice_and_must_agree_with_it(catalog):
    dograh = connection()
    config = pipeline(dograh)
    deepgram = catalog(connection("deepgram"))
    config["tts"] = selection(deepgram, voice="aura-2-asteria-en")
    catalog(dograh, default=True, configuration=config)
    result = await service.resolve_model_configuration(1)
    assert result.effective.tts.model == "aura-2"
    # Saved settings predate the field; the snapshot pins what was inferred.
    assert result.snapshot["services"]["tts"]["settings"]["model"] == "aura-2"
    # A model switch layered over the saved voice contradicts it.
    with pytest.raises(HTTPException):
        await service.resolve_model_configuration(
            1, api_override={"tts": {"settings": {"model": "flux"}}}
        )
    switched = await service.resolve_model_configuration(
        1,
        api_override={"tts": {"settings": {"model": "flux", "voice": "flux-maeve-en"}}},
    )
    assert switched.effective.tts.model == "flux"
    assert switched.effective.tts.voice == "flux-maeve-en"


def test_catalog_infers_the_same_model_as_the_runtime_for_saved_deepgram_voices():
    entry = service.model_connection_catalog()["services"]["tts"]["deepgram"]
    model = entry["settings_schema"]["properties"]["model"]
    for voice in ("flux-maeve-en", "aura-2-helena-en", "aura-asteria-en", "custom"):
        inferred = next(
            (
                family
                for prefix, family in model["default_by_voice_prefix"]
                if voice.startswith(prefix)
            ),
            model["default"],
        )
        runtime = service._build_service(
            "tts", "deepgram", {"api_key": "key"}, {}, {"voice": voice}
        )
        assert inferred == runtime.model


def test_catalog_separates_credentials_connection_and_model_fields():
    entry = service.model_connection_catalog()["services"]["llm"]["google_vertex"]
    assert "credentials" in entry["credential_fields"]
    assert "project_id" in entry["connection_fields"]
    assert "fallback_model" not in entry["settings_schema"]["properties"]
    assert "api_key" not in entry["settings_schema"]["properties"]


def test_catalog_exposes_empty_list_defaults_for_model_comparisons():
    services = service.model_connection_catalog()["services"]
    for role, provider, field in (
        ("llm", "openrouter", "provider_order"),
        ("stt", "dograh", "language_hints"),
    ):
        properties = services[role][provider]["settings_schema"]["properties"]
        assert properties[field]["default"] == []


@pytest.mark.parametrize(
    "provider,title,role",
    [
        ("openai", "OpenAI", "llm"),
        ("google", "Google", "llm"),
        ("google_vertex", "Google Vertex", "llm"),
    ],
)
def test_catalog_shares_provider_identity_across_standard_and_realtime(
    provider, title, role
):
    services = service.model_connection_catalog()["services"]
    assert services[role][provider]["title"] == title
    assert services["realtime"][provider]["title"] == title
    assert (
        services[role][provider]["settings_schema"]
        != services["realtime"][provider]["settings_schema"]
    )
    assert not any(
        key in {"openai_realtime", "google_realtime", "google_vertex_realtime"}
        for providers in services.values()
        for key in providers
    )


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "provider,realtime_provider,connection_settings",
    [
        ("openai", "openai_realtime", {}),
        ("google", "google_realtime", {}),
        ("google_vertex", "google_vertex_realtime", {"project_id": "project"}),
    ],
)
@pytest.mark.asyncio
async def test_one_account_runs_standard_and_realtime_with_pinned_credentials(
    catalog, provider, realtime_provider, connection_settings, legacy
):
    row = connection(realtime_provider if legacy else provider, keys=["one", "two"])
    row.connection_settings = connection_settings
    # OpenAI's default model has no temperature setting to override below.
    llm_settings = {"model": "gpt-6-luna"} if provider == "openai" else {}
    catalog(
        row,
        default=True,
        configuration={
            "version": 3,
            "mode": "realtime",
            "llm": selection(row, **llm_settings),
            "realtime": selection(row),
        },
    )
    resolved = await service.resolve_model_configuration(1)
    assert resolved.effective.llm.provider == provider
    assert resolved.effective.realtime.provider == realtime_provider
    assert resolved.effective.llm.api_key == resolved.effective.realtime.api_key
    assert resolved.snapshot["services"]["realtime"]["provider"] == realtime_provider

    # A pre-call settings override keeps the shared account and realtime pin.
    patched = await service.resolve_pre_call_model_configuration(
        1,
        resolved.snapshot,
        resolved.effective,
        PreCallModelOverride(llm={"settings": {"temperature": 0.3}}),
    )
    assert patched.effective.llm.temperature == 0.3
    assert patched.effective.realtime == resolved.effective.realtime

    row.credentials["api_key"] = ["rotated-one", "rotated-two"]
    row.is_active = False
    hydrated = await service.hydrate_model_configuration_snapshot(1, resolved.snapshot)
    assert hydrated.llm.provider == provider
    assert hydrated.realtime.provider == realtime_provider
    assert hydrated.llm.api_key == hydrated.realtime.api_key
    assert hydrated.realtime.api_key.startswith("rotated-")


@pytest.mark.asyncio
async def test_legacy_realtime_connection_switch_preserves_same_account_settings(
    catalog,
):
    old = connection("openai_realtime")
    catalog(
        old,
        default=True,
        configuration={
            "version": 3,
            "mode": "realtime",
            "llm": selection(old),
            "realtime": selection(old, voice="cedar"),
        },
    )
    new = catalog(connection("openai"))
    resolved = await service.resolve_model_configuration(
        1, api_override={"realtime": {"provider_connection_uuid": new.uuid}}
    )
    assert resolved.effective.realtime.voice == "cedar"


@pytest.mark.parametrize("provider", ["openai", "google_realtime"])
@pytest.mark.asyncio
async def test_snapshot_still_rejects_a_different_runtime_provider(catalog, provider):
    row = connection("openai")
    catalog(
        row,
        default=True,
        configuration={
            "version": 3,
            "mode": "realtime",
            "llm": selection(row),
            "realtime": selection(row),
        },
    )
    resolved = await service.resolve_model_configuration(1)
    resolved.snapshot["services"]["realtime"]["provider"] = provider
    with pytest.raises(HTTPException, match="Prepared provider does not match"):
        await service.hydrate_model_configuration_snapshot(1, resolved.snapshot)


def test_connection_validation_is_local_and_rejects_unknown_credentials():
    service.validate_provider_connection("dograh", {"api_key": ["one", "two"]}, {})
    with pytest.raises(HTTPException):
        service.validate_provider_connection("dograh", {"password": "secret"}, {})
    with pytest.raises(HTTPException):
        service.validate_provider_connection("dograh", {"api_key": ""}, {})


@pytest.mark.asyncio
async def test_transfer_can_reuse_existing_authorized_dograh_key(catalog):
    catalog(connection(keys=["other", "authorized"]), default=True)
    result = await service.resolve_model_configuration(
        1, preferred_dograh_key="authorized"
    )
    assert result.effective.llm.api_key == "authorized"
    with pytest.raises(HTTPException):
        await service.resolve_model_configuration(1, preferred_dograh_key="unrelated")


@pytest.mark.asyncio
async def test_embedding_index_compatibility_checks_only_selected_documents(
    monkeypatch,
):
    from api.schemas.ai_model_configuration import EffectiveAIModelConfiguration
    from api.services.configuration.registry import OpenAIEmbeddingsConfiguration

    lookup = AsyncMock(
        return_value=[{"model": "text-embedding-3-small", "dimension": 1536}]
    )
    monkeypatch.setattr(
        service.db_client, "get_model_configuration_embedding_spaces", lookup
    )
    effective = EffectiveAIModelConfiguration(
        embeddings=OpenAIEmbeddingsConfiguration(api_key="secret")
    )
    await service.validate_embedding_compatibility(1, effective, ["selected-document"])
    lookup.assert_awaited_once_with(1, document_uuids=["selected-document"])
    lookup.reset_mock()
    await service.validate_embedding_compatibility(1, effective, [])
    lookup.assert_not_awaited()
    with pytest.raises(HTTPException, match="require an embedding"):
        await service.validate_embedding_compatibility(
            1, EffectiveAIModelConfiguration(), ["selected-document"]
        )
    lookup.return_value = [{"model": "older-model", "dimension": 1536}]
    with pytest.raises(HTTPException, match="does not match"):
        await service.validate_embedding_compatibility(1, effective)
    lookup.return_value = [{"model": "text-embedding-3-small", "dimension": 384}]
    with pytest.raises(HTTPException, match="does not match"):
        await service.validate_embedding_compatibility(1, effective)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,expected_provider",
    [
        ("dograh", "dograh"),
        ("openai_realtime", "openai"),
        ("google_realtime", "google"),
        ("google_vertex_realtime", "google_vertex"),
    ],
)
async def test_http_connection_responses_and_errors_never_return_credentials(
    monkeypatch,
    provider,
    expected_provider,
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from api.routes.model_connections import router
    from api.services.auth.depends import get_user

    row = connection(provider, keys="private-secret")
    row.name = "Production account"
    monkeypatch.setattr(
        service.db_client, "list_provider_connections", AsyncMock(return_value=[row])
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        selected_organization_id=1
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/model-connections/provider-connections")
        assert response.status_code == 200
        assert response.json()[0]["provider"] == expected_provider
        assert response.json()[0]["configured_credentials"] == ["api_key"]
        assert "private-secret" not in response.text
        response = await client.patch(
            f"/model-connections/provider-connections/{row.uuid}",
            json={"credentials": {"api_key": "private-secret"}, "name": None},
        )
        assert response.status_code == 422
        assert "private-secret" not in response.text


@pytest.mark.parametrize(
    "provider,expected_provider",
    [
        ("openai", "openai"),
        ("openai_realtime", "openai"),
        ("google_realtime", "google"),
    ],
)
@pytest.mark.asyncio
async def test_creating_connections_stores_account_identity(
    monkeypatch, provider, expected_provider
):
    from unittest.mock import Mock

    from api.routes.model_connections import create_connection
    from api.schemas.model_connections import ProviderConnectionCreate

    row = connection(expected_provider)
    row.name = "Production account"
    create = AsyncMock(return_value=row)
    validate = Mock()
    monkeypatch.setattr(service.db_client, "create_provider_connection", create)
    monkeypatch.setattr(
        service.UserConfigurationValidator, "validate_connection", validate
    )
    response = await create_connection(
        ProviderConnectionCreate(
            name=row.name, provider=provider, credentials={"api_key": "secret"}
        ),
        SimpleNamespace(selected_organization_id=1, provider_id="user"),
    )
    assert response.provider == expected_provider
    create.assert_awaited_once_with(
        1,
        name=row.name,
        provider=expected_provider,
        credentials={"api_key": "secret"},
        connection_settings={},
    )
    validate.assert_called_once()
    assert validate.call_args.args[0].provider == expected_provider


def fallback_rule(row, condition=None, **settings):
    return {
        "condition": condition or {"type": "error"},
        "target": selection(row, **settings),
    }


@pytest.mark.asyncio
async def test_dograh_rejects_fallback_rules_but_allows_disabling_them(catalog):
    primary = connection()
    backup = connection("openai")
    catalog(primary)
    catalog(backup)
    config = {**pipeline(primary), "llm_fallback": {"rules": [fallback_rule(backup)]}}
    with pytest.raises(HTTPException, match="unavailable in Dograh mode") as exc:
        await service.resolve_inline_model_configuration(1, config)
    assert exc.value.status_code == 422

    config["llm_fallback"] = {"rules": []}
    resolved = await service.resolve_inline_model_configuration(1, config)
    assert resolved.effective.llm_fallback.rules == []


@pytest.mark.asyncio
async def test_dograh_override_must_disable_inherited_fallbacks(catalog):
    primary = connection("openai")
    dograh = connection()
    catalog(dograh)
    backup = connection("google")
    catalog(backup)
    config = {**pipeline(primary), "llm_fallback": {"rules": [fallback_rule(backup)]}}
    catalog(primary, default=True, configuration=config)
    override = {"llm": selection(dograh)}
    with pytest.raises(HTTPException, match="unavailable in Dograh mode"):
        await service.resolve_model_configuration(1, api_override=override)

    override["llm_fallback"] = {"rules": []}
    resolved = await service.resolve_model_configuration(1, api_override=override)
    assert resolved.effective.llm.provider == "dograh"
    assert resolved.effective.llm_fallback.rules == []


@pytest.mark.asyncio
async def test_fallback_snapshot_pins_settings_and_rotates_only_credentials(catalog):
    primary = connection("openai")
    backup = connection("openai", keys=["backup-a", "backup-b"])
    catalog(backup)
    config = pipeline(primary)
    config["llm_fallback"] = {
        "rules": [fallback_rule(backup, model="gpt-4.1", temperature=0.6)]
    }
    catalog(primary, default=True, configuration=config)
    resolved = await service.resolve_model_configuration(1)
    rule = resolved.effective.llm_fallback.rules[0]
    assert rule.target.provider == "openai" and rule.target.temperature == 0.6
    snapshot = resolved.snapshot
    target = snapshot["llm_fallback"]["rules"][0]["target"]
    index = target["api_key_index"]
    assert rule.target.api_key == backup.credentials["api_key"][index]
    assert "backup-a" not in str(snapshot) and "backup-b" not in str(snapshot)
    assert "api_key_index" not in str(service.public_snapshot(snapshot))
    backup.credentials = {"api_key": ["rotated-a", "rotated-b"]}
    backup.is_active = False  # Existing run can hydrate its pinned connection.
    backup.connection_settings = {"base_url": "https://changed.example.com/v1"}
    hydrated = await service.hydrate_model_configuration_snapshot(1, snapshot)
    target_config = hydrated.llm_fallback.rules[0].target
    assert target_config.api_key == backup.credentials["api_key"][index]
    assert (
        target_config.model == "gpt-4.1"
        and target_config.base_url != "https://changed.example.com/v1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["other_org", "archived", "unsupported_role"])
async def test_fallback_references_are_active_org_owned_llm_connections(
    catalog, invalid
):
    primary = connection("openai")
    backup = connection("openai" if invalid != "unsupported_role" else "deepgram")
    if invalid == "other_org":
        backup.organization_id = 2
    if invalid == "archived":
        backup.is_active = False
    catalog(backup)
    config = pipeline(primary)
    config["llm_fallback"] = {"rules": [fallback_rule(backup)]}
    catalog(primary, default=True, configuration=config)
    with pytest.raises(HTTPException) as exc:
        await service.resolve_model_configuration(1)
    assert exc.value.status_code in (404, 422)
    assert "secret" not in exc.value.detail


@pytest.mark.asyncio
async def test_fallback_policies_inherit_replace_and_disable_atomically(catalog):
    primary = connection("openai")
    backup = connection("openai")
    catalog(backup)
    config = pipeline(primary)
    config["llm_fallback"] = {"rules": [fallback_rule(backup)]}
    catalog(primary, default=True, configuration=config)
    inherited = await service.resolve_model_configuration(
        1, workflow_override={"llm": {"settings": {"temperature": 0.2}}}
    )
    assert inherited.effective.llm_fallback.rules[0].condition.type == "error"
    replaced = await service.resolve_model_configuration(
        1,
        workflow_override={
            "llm_fallback": {
                "rules": [fallback_rule(backup, {"type": "no_output", "after_ms": 900})]
            }
        },
    )
    assert len(replaced.effective.llm_fallback.rules) == 1
    assert replaced.effective.llm_fallback.rules[0].condition.after_ms == 900
    disabled = await service.resolve_model_configuration(
        1, api_override={"llm_fallback": {"rules": []}}
    )
    assert disabled.effective.llm_fallback.rules == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings",
    [{"api_key": "injected"}, {"location": "global"}, {"fallback_model": "nested"}],
)
async def test_fallback_settings_cannot_inject_credentials_connections_or_recursion(
    catalog, settings
):
    primary = connection("openai")
    backup = connection("openai")
    catalog(backup)
    config = pipeline(primary)
    config["llm_fallback"] = {"rules": [fallback_rule(backup, **settings)]}
    catalog(primary, default=True, configuration=config)
    with pytest.raises(HTTPException) as exc:
        await service.resolve_model_configuration(1)
    assert exc.value.status_code == 422
    assert "injected" not in exc.value.detail


@pytest.mark.asyncio
async def test_fallback_cannot_repeat_primary_connection_and_settings(catalog):
    primary = connection("openai")
    config = pipeline(primary)
    config["llm_fallback"] = {"rules": [fallback_rule(primary)]}
    catalog(primary, default=True, configuration=config)
    with pytest.raises(HTTPException, match="must differ"):
        await service.resolve_model_configuration(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pipeline", "realtime"])
@pytest.mark.parametrize(
    "condition", [{"type": "error"}, {"type": "no_output", "after_ms": 900}]
)
async def test_dograh_cannot_be_a_fallback_target(catalog, mode, condition):
    primary = connection("openai")
    backup = connection("dograh", keys="managed-key")
    catalog(backup)
    config = pipeline(primary)
    if mode == "realtime":
        realtime = connection("openai_realtime")
        catalog(realtime)
        config = {
            "version": 3,
            "mode": mode,
            "llm": selection(primary),
            "realtime": selection(realtime),
        }
    catalog(primary, default=True, configuration=config)
    policy = {"rules": [fallback_rule(backup, condition)]}
    with pytest.raises(HTTPException, match="cannot be a fallback target") as exc:
        await service.resolve_inline_model_configuration(
            1, {**config, "llm_fallback": policy}
        )
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException, match="cannot be a fallback target") as exc:
        await service.resolve_model_configuration(
            1, api_override={"llm_fallback": policy}
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model, exposes_eot",
    [
        ("nova-3-general", False),
        ("nova-3-medical", False),
        ("custom-nova-model", False),
        ("flux-general-en", True),
        ("flux-general-multi", True),
    ],
)
@pytest.mark.parametrize("custom_settings", [False, True])
async def test_only_flux_snapshots_include_eot_settings(
    catalog, model, exposes_eot, custom_settings
):
    managed = connection()
    catalog(managed, default=True)
    deepgram = catalog(connection(provider="deepgram"))
    turn_settings = {
        "eot_threshold": 0.95,
        "eager_eot_threshold": 0.6,
        "eot_timeout_ms": 15000,
    }
    if not custom_settings:
        turn_settings = {
            "eot_threshold": 0.7,
            "eager_eot_threshold": 0.5,
            "eot_timeout_ms": 3000,
        }
    supplied_settings = turn_settings if custom_settings else {}
    result = await service.resolve_model_configuration(
        1,
        workflow_override={
            "stt": selection(deepgram, model=model, **supplied_settings)
        },
    )
    settings = result.snapshot["services"]["stt"]["settings"]
    serialized = result.effective.model_dump(mode="json")["stt"]
    assert settings["model"] == model
    for values in (settings, serialized):
        if exposes_eot:
            assert {key: values[key] for key in turn_settings} == turn_settings
        else:
            assert turn_settings.keys().isdisjoint(values)


async def test_hosted_snapshot_pins_endpoint_when_credentials_rotate(
    catalog, monkeypatch
):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    row = connection("openai")
    catalog(row, default=True, configuration=pipeline(row))
    result = await service.resolve_model_configuration(1)
    row.credentials = {"api_key": "rotated"}
    restored = await service.hydrate_model_configuration_snapshot(1, result.snapshot)
    assert restored.llm.api_key == "rotated"

    row.connection_settings = {"base_url": "https://changed.example/v1"}
    with pytest.raises(HTTPException, match="endpoint changed"):
        await service.hydrate_model_configuration_snapshot(1, result.snapshot)
