from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import TypeAdapter, ValidationError

from api.services.configuration import check_validity
from api.services.configuration.check_validity import UserConfigurationValidator
from api.services.configuration.registry import (
    ITERACOMPUTE_API_BASE_URL,
    ITERACOMPUTE_MODELS,
    REGISTRY,
    IteraComputeLLMConfiguration,
    LLMConfig,
    ServiceProviders,
    ServiceType,
)
from api.services.pipecat.service_factory import (
    create_llm_service,
    create_llm_service_from_provider,
)


def test_iteracompute_llm_configuration_defaults_and_registry():
    config = IteraComputeLLMConfiguration(api_key="ic-test-key")

    assert config.provider == ServiceProviders.ITERACOMPUTE
    assert config.model == "deepseek/deepseek-v4.1-flash"
    assert config.base_url == ITERACOMPUTE_API_BASE_URL
    assert "deepseek/deepseek-v4.1-flash" in ITERACOMPUTE_MODELS
    assert (
        REGISTRY[ServiceType.LLM][ServiceProviders.ITERACOMPUTE]
        is IteraComputeLLMConfiguration
    )


def test_iteracompute_llm_discriminator_parses_llm_config():
    config = TypeAdapter(LLMConfig).validate_python(
        {
            "provider": "iteracompute",
            "api_key": "ic-test-key",
            "model": "anthropic/claude-sonnet-5-5",
            "base_url": ITERACOMPUTE_API_BASE_URL,
        }
    )

    assert isinstance(config, IteraComputeLLMConfiguration)
    assert config.model == "anthropic/claude-sonnet-5-5"
    assert config.base_url == ITERACOMPUTE_API_BASE_URL


def test_iteracompute_claude_post_46_model_clears_explicit_temperature():
    config = IteraComputeLLMConfiguration(
        api_key="ic-test-key",
        model="anthropic/claude-sonnet-5-5",
        temperature=0.5,
    )
    assert config.temperature is None


def test_iteracompute_enforces_temperature_upper_bound():
    with pytest.raises(ValidationError):
        IteraComputeLLMConfiguration(
            api_key="ic-test-key",
            model="deepseek/deepseek-v4.1-flash",
            temperature=2.1,
        )


def test_create_iteracompute_llm_service_uses_openai_service():
    user_config = SimpleNamespace(
        llm=IteraComputeLLMConfiguration(api_key="ic-test-key")
    )

    with patch("api.services.pipecat.service_factory.OpenAILLMService") as mock_service:
        create_llm_service(user_config)

    assert mock_service.call_count == 1
    kwargs = mock_service.call_args.kwargs
    assert kwargs["api_key"] == "ic-test-key"
    assert kwargs["base_url"] == ITERACOMPUTE_API_BASE_URL
    assert kwargs["settings"].model == "deepseek/deepseek-v4.1-flash"
    assert kwargs["settings"].temperature == 0.1


def test_create_iteracompute_llm_service_from_provider_defaults_base_url():
    with patch("api.services.pipecat.service_factory.OpenAILLMService") as mock_service:
        create_llm_service_from_provider(
            ServiceProviders.ITERACOMPUTE.value,
            "openai/gpt-6.1-sol",
            "ic-test-key",
        )

    kwargs = mock_service.call_args.kwargs
    assert kwargs["api_key"] == "ic-test-key"
    assert kwargs["base_url"] == ITERACOMPUTE_API_BASE_URL
    assert kwargs["settings"].model == "openai/gpt-6.1-sol"


def test_iteracompute_api_key_validation_uses_chat_completions_not_models_list(
    monkeypatch,
):
    captured = {}

    class FakeModels:
        def list(self):
            raise AssertionError("GET /v1/models is public and must not validate keys")

    class FakeCompletions:
        def create(self, **kwargs):
            captured["request"] = kwargs
            return SimpleNamespace(id="chatcmpl-test")

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured["client"] = kwargs
            self.models = FakeModels()
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(check_validity.openai, "OpenAI", FakeOpenAI)

    config = IteraComputeLLMConfiguration(
        api_key="ic-test-key",
        model="openai/gpt-6.1-sol",
    )
    is_valid = UserConfigurationValidator()._check_api_key(
        ServiceProviders.ITERACOMPUTE.value, "ic-test-key", config
    )

    assert is_valid is True
    assert captured["client"] == {
        "api_key": "ic-test-key",
        "base_url": ITERACOMPUTE_API_BASE_URL,
        "timeout": 10.0,
        "max_retries": 0,
    }
    assert captured["request"] == {
        "model": "openai/gpt-6.1-sol",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 128,
    }


def test_iteracompute_api_key_validation_reports_iteracompute_auth_error(monkeypatch):
    class FakeAuthenticationError(Exception):
        pass

    class FakeCompletions:
        def create(self, **kwargs):
            raise FakeAuthenticationError

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(check_validity.openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(
        check_validity.openai, "AuthenticationError", FakeAuthenticationError
    )

    config = IteraComputeLLMConfiguration(api_key="ic-bad-key")
    with pytest.raises(ValueError) as exc_info:
        UserConfigurationValidator()._check_api_key(
            ServiceProviders.ITERACOMPUTE.value, "ic-bad-key", config
        )

    message = str(exc_info.value)
    assert "Invalid IteraCompute API key" in message
    assert "iteracompute.com/api-keys" in message
    assert "Invalid OpenAI API key" not in message


def test_iteracompute_api_key_validation_reports_permission_denied_separately(
    monkeypatch,
):
    class FakePermissionDeniedError(Exception):
        status_code = 403

    class FakeCompletions:
        def create(self, **kwargs):
            raise FakePermissionDeniedError

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(check_validity.openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(
        check_validity.openai,
        "PermissionDeniedError",
        FakePermissionDeniedError,
    )

    config = IteraComputeLLMConfiguration(
        api_key="ic-restricted-key",
        model="openai/gpt-6.1-sol",
    )
    with pytest.raises(ValueError) as exc_info:
        UserConfigurationValidator()._check_api_key(
            ServiceProviders.ITERACOMPUTE.value, "ic-restricted-key", config
        )

    message = str(exc_info.value)
    assert "HTTP 403" in message
    assert "openai/gpt-6.1-sol" in message
    assert "Invalid IteraCompute API key" not in message
