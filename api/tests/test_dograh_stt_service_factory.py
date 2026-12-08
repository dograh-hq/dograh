from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import pytest
from pipecat.services.settings import NOT_GIVEN
from pipecat.transcriptions.language import Language

from api.services.configuration.registry import DograhSTTService, ServiceProviders
from api.services.pipecat.audio_config import AudioConfig
from api.services.pipecat.service_factory import (
    create_stt_service,
    dograh_stt_uses_flux_language,
    stt_uses_external_turns,
)


def _audio_config() -> AudioConfig:
    return AudioConfig(
        transport_in_sample_rate=16000,
        transport_out_sample_rate=16000,
    )


def _dograh_config(language: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        stt=SimpleNamespace(
            provider=ServiceProviders.DOGRAH.value,
            api_key="mps-key",
            model="default",
            language=language,
        )
    )


@pytest.mark.parametrize(
    ("language", "uses_flux"),
    [
        (None, True),
        ("multi", True),
        ("es", True),
        ("en-GB", True),
        ("pt-BR", True),
        ("fr-CA", True),
        ("es-419", True),
        ("EN-gb", True),
        ("ar", False),
        ("ar-SA", False),
        ("zh-CN", False),
        ("ko-KR", False),
    ],
)
def test_dograh_flux_routing_and_turn_strategies_agree(language, uses_flux):
    assert dograh_stt_uses_flux_language(language) is uses_flux
    assert stt_uses_external_turns(_dograh_config(language)) is uses_flux


def test_create_dograh_multi_uses_flux_service_without_language_hint():
    user_config = _dograh_config("multi")

    with (
        patch(
            "api.services.pipecat.service_factory.DograhFluxSTTService"
        ) as flux_service,
        patch("api.services.pipecat.service_factory.DograhSTTService") as stt_service,
    ):
        create_stt_service(user_config, _audio_config(), correlation_id="corr-123")

    flux_service.assert_called_once()
    stt_service.assert_not_called()
    kwargs = flux_service.call_args.kwargs
    assert kwargs["correlation_id"] == "corr-123"
    assert kwargs["settings"].model == "flux-general-multi"
    assert kwargs["settings"].language_hints is NOT_GIVEN


@pytest.mark.parametrize(
    ("language", "hint"),
    [("es", Language.ES), ("en-GB", Language.EN), ("pt-BR", Language.PT)],
)
def test_create_dograh_supported_language_uses_flux_service_with_hint(language, hint):
    user_config = _dograh_config(language)

    with (
        patch(
            "api.services.pipecat.service_factory.DograhFluxSTTService"
        ) as flux_service,
        patch("api.services.pipecat.service_factory.DograhSTTService") as stt_service,
    ):
        create_stt_service(user_config, _audio_config(), keyterms=["Dograh"])

    flux_service.assert_called_once()
    stt_service.assert_not_called()
    kwargs = flux_service.call_args.kwargs
    assert kwargs["settings"].model == "flux-general-multi"
    assert kwargs["settings"].language_hints == [hint]
    assert kwargs["settings"].keyterm == ["Dograh"]


@pytest.mark.parametrize(
    ("language", "hints"),
    [("multi", ["en", "es"]), ("en-GB", ["EN-US", "es", "es-419"])],
)
def test_dograh_flux_sends_combined_language_hints_to_proxy(language, hints):
    config = SimpleNamespace(
        stt=DograhSTTService(api_key="mps-key", language=language, language_hints=hints)
    )
    service = create_stt_service(config, _audio_config(), correlation_id="corr-123")

    query = parse_qs(service._build_query_string())
    assert query["model"] == ["flux-general-multi"]
    assert query["language_hint"] == ["en", "es"]
    assert query["correlation_id"] == ["corr-123"]


def test_dograh_stt_rejects_unsupported_language_hints():
    with pytest.raises(
        ValueError, match="Unsupported Flux multilingual language hints: ta"
    ):
        DograhSTTService(api_key="mps-key", language_hints=["en", "ta"])


@pytest.mark.parametrize("language", ["ar", "ar-SA", "zh-CN", "ko-KR"])
def test_create_dograh_unsupported_language_falls_back_to_standard_stt_service(
    language,
):
    user_config = _dograh_config(language)
    # Saved Flux hints must not change routing for a non-Flux language.
    user_config.stt.language_hints = ["en", "es"]

    with (
        patch(
            "api.services.pipecat.service_factory.DograhFluxSTTService"
        ) as flux_service,
        patch("api.services.pipecat.service_factory.DograhSTTService") as stt_service,
    ):
        create_stt_service(
            user_config,
            _audio_config(),
            keyterms=["Dograh"],
            correlation_id="corr-123",
        )

    flux_service.assert_not_called()
    stt_service.assert_called_once()
    kwargs = stt_service.call_args.kwargs
    assert kwargs["correlation_id"] == "corr-123"
    assert kwargs["settings"].model == "default"
    assert kwargs["settings"].language == language
    assert kwargs["keyterms"] == ["Dograh"]


@pytest.mark.parametrize(
    "extra_settings",
    [{}, {"eot_timeout_ms": 15000, "eot_threshold": 0.95, "eager_eot_threshold": 0.6}],
)
def test_legacy_dograh_flux_keeps_fixed_turn_settings(extra_settings):
    config = _dograh_config("multi")
    # Even a stale snapshot or caller-supplied attribute cannot tune managed STT.
    for name, value in extra_settings.items():
        setattr(config.stt, name, value)
    service = create_stt_service(config, _audio_config())
    query = parse_qs(service._build_query_string())
    assert query["eot_timeout_ms"] == ["3000"]
    assert query["eot_threshold"] == ["0.7"]
    assert query["eager_eot_threshold"] == ["0.5"]


@pytest.mark.asyncio
async def test_editor_shows_flux_settings_until_bridge_snapshot(monkeypatch):
    from unittest.mock import AsyncMock

    from api.routes import model_connections

    fields = {"eot_threshold", "eager_eot_threshold", "eot_timeout_ms"}
    row = SimpleNamespace(value={"version": 1, "stt": {"stream": {}}})
    read = AsyncMock(side_effect=[None, row])
    monkeypatch.setattr(model_connections.db_client, "get_configuration", read)
    user = SimpleNamespace(selected_organization_id=12)
    assert fields.issubset(
        (await model_connections.get_catalog(user))["services"]["stt"]["dograh"][
            "settings_schema"
        ]["properties"]
    )
    assert fields.isdisjoint(
        (await model_connections.get_catalog(user))["services"]["stt"]["dograh"][
            "settings_schema"
        ]["properties"]
    )
    read.assert_awaited_with(12, "mps_capabilities")


def test_uk_bridge_negotiates_language_and_turns_together():
    from api.services.managed_model_services import stt_capabilities

    snapshot = {
        "version": 1,
        "stt": {"default_language": "en-GB", "stream": {"languages": ["en-GB"]}},
    }
    stt = stt_capabilities(snapshot)
    config = _dograh_config("multi")
    assert not stt_uses_external_turns(config, stt)
    with patch("api.services.pipecat.service_factory.DograhSTTService") as stream:
        create_stt_service(config, _audio_config(), capabilities=stt)
    assert stream.call_args.kwargs["settings"].language == "en-GB"
    with pytest.raises(ValueError, match="doesn't transcribe es"):
        create_stt_service(_dograh_config("es"), _audio_config(), capabilities=stt)
    assert stt_uses_external_turns(config, {**stt, "flux": {"languages": ["en"]}})
    assert stt_uses_external_turns(config, stt_capabilities({**snapshot, "version": 2}))
