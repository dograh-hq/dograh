from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import pytest
from pipecat.services.settings import NOT_GIVEN
from pipecat.transcriptions.language import Language
from pydantic import ValidationError

from api.services.configuration.registry import (
    DeepgramSTTConfiguration,
    ServiceProviders,
)
from api.services.pipecat.audio_config import AudioConfig
from api.services.pipecat.service_factory import create_stt_service


def test_deepgram_stt_schema_includes_flux_multilingual_language_options():
    language_schema = DeepgramSTTConfiguration.model_json_schema()["properties"][
        "language"
    ]

    assert "flux-general-multi" in language_schema["model_options"]
    assert "multi" in language_schema["model_options"]["flux-general-multi"]
    assert "es" in language_schema["model_options"]["flux-general-multi"]


@pytest.mark.parametrize(
    ("language", "hint"),
    [("es", Language.ES), ("en-GB", Language.EN), ("pt-BR", Language.PT)],
)
def test_create_deepgram_flux_multi_uses_flux_service_with_language_hint(
    language, hint
):
    user_config = SimpleNamespace(
        stt=SimpleNamespace(
            provider=ServiceProviders.DEEPGRAM.value,
            api_key="test-key",
            model="flux-general-multi",
            language=language,
        )
    )
    audio_config = AudioConfig(
        transport_in_sample_rate=16000,
        transport_out_sample_rate=16000,
    )

    with patch(
        "api.services.pipecat.service_factory.DeepgramFluxSTTService"
    ) as mock_service:
        create_stt_service(user_config, audio_config)

    kwargs = mock_service.call_args.kwargs
    assert kwargs["settings"].model == "flux-general-multi"
    assert kwargs["settings"].language_hints == [hint]


def test_create_deepgram_flux_multi_omits_auto_detect_language_hint():
    user_config = SimpleNamespace(
        stt=SimpleNamespace(
            provider=ServiceProviders.DEEPGRAM.value,
            api_key="test-key",
            model="flux-general-multi",
            language="multi",
        )
    )
    audio_config = AudioConfig(
        transport_in_sample_rate=16000,
        transport_out_sample_rate=16000,
    )

    with patch(
        "api.services.pipecat.service_factory.DeepgramFluxSTTService"
    ) as mock_service:
        create_stt_service(user_config, audio_config)

    kwargs = mock_service.call_args.kwargs
    assert kwargs["settings"].model == "flux-general-multi"
    assert kwargs["settings"].language_hints is NOT_GIVEN


def test_create_deepgram_flux_uses_custom_eot_params_when_set():
    user_config = SimpleNamespace(
        stt=SimpleNamespace(
            provider=ServiceProviders.DEEPGRAM.value,
            api_key="test-key",
            model="flux-general-en",
            language="en",
            eot_timeout_ms=5000,
            eot_threshold=0.9,
            eager_eot_threshold=0.3,
        )
    )
    audio_config = AudioConfig(
        transport_in_sample_rate=16000,
        transport_out_sample_rate=16000,
    )

    with patch(
        "api.services.pipecat.service_factory.DeepgramFluxSTTService"
    ) as mock_service:
        create_stt_service(user_config, audio_config)

    kwargs = mock_service.call_args.kwargs
    assert kwargs["settings"].eot_timeout_ms == 5000
    assert kwargs["settings"].eot_threshold == 0.9
    assert kwargs["settings"].eager_eot_threshold == 0.3


def test_create_deepgram_flux_defaults_eot_params_when_unset():
    user_config = SimpleNamespace(
        stt=SimpleNamespace(
            provider=ServiceProviders.DEEPGRAM.value,
            api_key="test-key",
            model="flux-general-en",
            language="en",
        )
    )
    audio_config = AudioConfig(
        transport_in_sample_rate=16000,
        transport_out_sample_rate=16000,
    )

    with patch(
        "api.services.pipecat.service_factory.DeepgramFluxSTTService"
    ) as mock_service:
        create_stt_service(user_config, audio_config)

    kwargs = mock_service.call_args.kwargs
    defaults = DeepgramSTTConfiguration.model_fields
    assert kwargs["settings"].eot_timeout_ms == defaults["eot_timeout_ms"].default
    assert kwargs["settings"].eot_threshold == defaults["eot_threshold"].default
    assert (
        kwargs["settings"].eager_eot_threshold
        == defaults["eager_eot_threshold"].default
    )


def test_deepgram_stt_rejects_out_of_range_eot_threshold():
    with pytest.raises(ValidationError):
        DeepgramSTTConfiguration(
            provider=ServiceProviders.DEEPGRAM,
            api_key="test-key",
            model="flux-general-en",
            eot_threshold=1.01,
        )


def test_deepgram_stt_rejects_eager_eot_threshold_above_eot_threshold():
    with pytest.raises(ValidationError):
        DeepgramSTTConfiguration(
            provider=ServiceProviders.DEEPGRAM,
            api_key="test-key",
            model="flux-general-en",
            eot_threshold=0.6,
            eager_eot_threshold=0.7,
        )


def test_deepgram_stt_rejects_eager_eot_threshold_below_range():
    with pytest.raises(ValidationError):
        DeepgramSTTConfiguration(
            provider=ServiceProviders.DEEPGRAM,
            api_key="test-key",
            model="flux-general-en",
            eager_eot_threshold=0.2,
        )


def test_deepgram_stt_rejects_eot_threshold_below_range():
    with pytest.raises(ValidationError):
        DeepgramSTTConfiguration(
            provider=ServiceProviders.DEEPGRAM,
            api_key="test-key",
            model="flux-general-en",
            eot_threshold=0.4,
        )


def test_deepgram_stt_rejects_eot_timeout_ms_below_range():
    with pytest.raises(ValidationError):
        DeepgramSTTConfiguration(
            provider=ServiceProviders.DEEPGRAM,
            api_key="test-key",
            model="flux-general-en",
            eot_timeout_ms=100,
        )


def test_deepgram_stt_rejects_eot_timeout_ms_above_range():
    with pytest.raises(ValidationError):
        DeepgramSTTConfiguration(
            provider=ServiceProviders.DEEPGRAM,
            api_key="test-key",
            model="flux-general-en",
            eot_timeout_ms=60001,
        )


def _create_flux_multi(language: str, language_hints: list[str]):
    config = DeepgramSTTConfiguration(
        api_key="test-key",
        model="flux-general-multi",
        language=language,
        language_hints=language_hints,
    )
    audio_config = AudioConfig(
        transport_in_sample_rate=16000,
        transport_out_sample_rate=16000,
    )

    with patch(
        "api.services.pipecat.service_factory.DeepgramFluxSTTService"
    ) as mock_service:
        create_stt_service(SimpleNamespace(stt=config), audio_config)
    return mock_service.call_args.kwargs["settings"]


def test_deepgram_stt_schema_shows_language_hints_only_for_flux_multi():
    hints_schema = DeepgramSTTConfiguration.model_json_schema()["properties"][
        "language_hints"
    ]

    assert hints_schema["type"] == "array"
    assert hints_schema["visible_for_models"] == ["flux-general-multi"]
    assert "hi" in hints_schema["examples"]


def test_create_deepgram_flux_multi_sends_every_language_hint():
    settings = _create_flux_multi("multi", ["hi", "en"])

    assert settings.language_hints == [Language.HI, Language.EN]


def test_create_deepgram_flux_multi_combines_language_with_hints_once():
    settings = _create_flux_multi("hi", ["en", "hi"])

    assert settings.language_hints == [Language.HI, Language.EN]


def test_deepgram_stt_rejects_language_hints_flux_does_not_support():
    with pytest.raises(ValueError, match="ta"):
        DeepgramSTTConfiguration(
            api_key="test-key",
            model="flux-general-multi",
            language_hints=["en", "ta"],
        )


@pytest.mark.parametrize(
    "threshold, timeout", [(0.5, 500), (0.95, 15000), (1.0, 60000)]
)
def test_flux_current_documented_limits(threshold, timeout):
    config = DeepgramSTTConfiguration(
        api_key="test-key",
        model="flux-general-multi",
        eot_threshold=threshold,
        eot_timeout_ms=timeout,
    )
    assert config.eot_threshold == threshold
    assert config.eot_timeout_ms == timeout


@pytest.mark.parametrize(
    "values",
    [
        {"eot_threshold": 1.01},
        {"eot_threshold": 0.49},
        {"eot_timeout_ms": 499},
        {"eot_timeout_ms": 60001},
        {"eager_eot_threshold": 0.29},
        {"eager_eot_threshold": 0.91, "eot_threshold": 1.0},
        {"eager_eot_threshold": 0.8, "eot_threshold": 0.7},
    ],
)
def test_flux_invalid_limits(values):
    with pytest.raises(ValidationError):
        DeepgramSTTConfiguration(
            api_key="test-key", model="flux-general-multi", **values
        )


@pytest.mark.parametrize(
    "model",
    ["flux-general-en", "flux-general-multi"],
)
def test_saved_flux_turn_settings_reach_connection_query(model):
    config = DeepgramSTTConfiguration(
        api_key="test-key",
        model=model,
        language="en",
        eot_threshold=0.95,
        eager_eot_threshold=0.6,
        eot_timeout_ms=15000,
    )
    restored = DeepgramSTTConfiguration.model_validate_json(config.model_dump_json())
    service = create_stt_service(
        SimpleNamespace(stt=restored),
        AudioConfig(transport_in_sample_rate=16000, transport_out_sample_rate=16000),
    )

    query = parse_qs(service._build_query_string())
    assert query["eot_threshold"] == ["0.95"]
    assert query["eager_eot_threshold"] == ["0.6"]
    assert query["eot_timeout_ms"] == ["15000"]


def test_flux_eot_fields_are_only_visible_for_flux_models():
    from api.services.configuration.model_connections import model_connection_catalog

    schema = model_connection_catalog()["services"]["stt"]["deepgram"][
        "settings_schema"
    ]
    for field in ("eot_threshold", "eager_eot_threshold", "eot_timeout_ms"):
        assert schema["properties"][field]["visible_for_models"] == [
            "flux-general-en",
            "flux-general-multi",
        ]
