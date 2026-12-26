from unittest.mock import patch

import pytest
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.openai.responses.llm import OpenAIResponsesHttpLLMService

from api.services.pipecat.service_factory import (
    OpenAILLMService,
    create_llm_service_from_provider,
)


def _settings(model: str, provider: str = "openai"):
    with patch("api.services.pipecat.service_factory.OpenAILLMService") as mock_service:
        create_llm_service_from_provider(
            provider=provider, model=model, api_key="test-key"
        )
    return mock_service.call_args.kwargs["settings"]


@pytest.mark.parametrize(
    "model",
    [
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "gpt-5-2025-08-07",
        "gpt-5-mini-2025-08-07",
    ],
)
def test_first_gpt5_releases_send_minimal_effort(model):
    # These releases reject "none".
    assert _settings(model).extra == {
        "reasoning_effort": "minimal",
        "verbosity": "low",
    }


@pytest.mark.parametrize(
    "model",
    [
        "gpt-5.1",
        "gpt-5.4-mini",
        "gpt-5.5-2026-04-23",
        "gpt-5.6-terra",
    ],
)
def test_later_gpt5_releases_send_none_effort(model):
    # These reject "minimal", and accept function tools only with "none".
    assert _settings(model).extra == {
        "reasoning_effort": "none",
        "verbosity": "low",
    }


def test_provider_prefixed_gpt5_model_uses_its_base_name():
    assert _settings("openai/gpt-5-mini", provider="atlascloud").extra == {
        "reasoning_effort": "minimal",
        "verbosity": "low",
    }


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6-luna-2026-10-01"])
def test_luna_disables_reasoning_for_chat_completion_tools(model):
    settings = _settings(model)
    assert settings.extra == {"reasoning_effort": "none"}
    assert settings.temperature == 0.1


def test_gpt41_sends_no_reasoning_effort():
    settings = _settings("gpt-4.1")

    assert "reasoning_effort" not in (settings.extra or {})
    assert settings.temperature == 0.1


@pytest.mark.parametrize(
    "model",
    ["gpt-5.99-test", "gpt-7-test", "unseen-model"],
)
@pytest.mark.parametrize("base_url", [None, "https://API.OPENAI.COM/v1/"])
async def test_new_openai_models_use_responses_with_provider_defaults(model, base_url):
    service = create_llm_service_from_provider(
        "openai", model, "test-key", base_url=base_url, temperature=0.8
    )
    assert isinstance(service, OpenAIResponsesHttpLLMService)
    async with service._client:
        params = await service._workflow_params(LLMContext())
    assert params["model"] == model
    assert params["store"] is False
    assert (
        not {"reasoning", "reasoning_effort", "verbosity", "temperature", "top_p"}
        & params.keys()
    )


async def test_known_responses_models_keep_pipecat_reasoning_default():
    service = create_llm_service_from_provider("openai", "gpt-6.1-sol", "test-key")
    async with service._client:
        params = await service._workflow_params(LLMContext())
    assert params["reasoning"] == {"effort": "low"}


@pytest.mark.parametrize(
    "provider, base_url",
    [("openai", "https://api.openai.com.example.org/v1"), ("atlascloud", None)],
)
async def test_unknown_gateway_models_keep_chat_completions(provider, base_url):
    service = create_llm_service_from_provider(
        provider, "unseen-model", "test-key", base_url=base_url, temperature=0.8
    )
    assert isinstance(service, OpenAILLMService)
    async with service._client:
        assert (
            service.build_chat_completion_params({"messages": []})["temperature"] == 0.8
        )
