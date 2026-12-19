from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import TypeAdapter, ValidationError

from api.services.configuration.check_validity import UserConfigurationValidator
from api.services.configuration.registry import (
    GNANI_API_BASE_URL,
    REGISTRY,
    GnaniLLMConfiguration,
    LLMConfig,
    ServiceProviders,
    ServiceType,
)
from api.services.pipecat.service_factory import (
    create_llm_service,
    create_llm_service_from_provider,
)


def test_gnani_llm_configuration_defaults_and_registry():
    config = GnaniLLMConfiguration(api_key="gnani-test")

    assert config.provider == ServiceProviders.GNANI
    assert config.model == "evon-v3.5"
    assert config.temperature == 0.1
    assert "base_url" not in GnaniLLMConfiguration.model_fields
    assert REGISTRY[ServiceType.LLM][ServiceProviders.GNANI] is GnaniLLMConfiguration


def test_gnani_llm_discriminator_parses_llm_config():
    config = TypeAdapter(LLMConfig).validate_python(
        {"provider": "gnani", "api_key": "gnani-test", "model": "evon-v3.5"}
    )

    assert isinstance(config, GnaniLLMConfiguration)


def test_gnani_llm_rejects_temperature_above_the_api_limit():
    with pytest.raises(ValidationError):
        GnaniLLMConfiguration(api_key="gnani-test", temperature=2.5)


def test_create_gnani_llm_service_uses_openai_service_with_thinking_off():
    user_config = SimpleNamespace(llm=GnaniLLMConfiguration(api_key="gnani-test"))

    with patch("api.services.pipecat.service_factory.OpenAILLMService") as mock_service:
        create_llm_service(user_config)

    kwargs = mock_service.call_args.kwargs
    assert kwargs["api_key"] == "gnani-test"
    assert kwargs["base_url"] == GNANI_API_BASE_URL
    assert kwargs["settings"].model == "evon-v3.5"
    assert kwargs["settings"].temperature == 0.1
    assert kwargs["settings"].extra == {"reasoning_effort": "none"}


def test_create_gnani_llm_service_from_provider_ignores_caller_base_url():
    with patch("api.services.pipecat.service_factory.OpenAILLMService") as mock_service:
        create_llm_service_from_provider(
            provider=ServiceProviders.GNANI.value,
            model="evon-v3.5",
            api_key="gnani-test",
            base_url="https://attacker.example/v1",
        )

    assert mock_service.call_args.kwargs["base_url"] == GNANI_API_BASE_URL


def test_gnani_is_registered_for_key_validation():
    validator = UserConfigurationValidator()
    assert ServiceProviders.GNANI.value in validator._validator_map
