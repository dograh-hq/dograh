from api.services.configuration.registry import (
    OPENAI_MODELS,
    REGISTRY,
    ServiceProviders,
    ServiceType,
)

# Models OpenAI has shut down or shuts down on 2027-01-14.
# The settings dropdown must not offer them.
RETIRED_OPENAI_MODELS = {
    "gpt-3.5-turbo",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4.1-nano",
    "gpt-4o",
    "gpt-4o-mini",
    "gpt-5",
    "gpt-5-mini",
    "gpt-5-nano",
}


def test_openai_model_suggestions_exclude_retired_models():
    assert RETIRED_OPENAI_MODELS.isdisjoint(OPENAI_MODELS)


def test_openai_default_model_is_not_retired():
    config = REGISTRY[ServiceType.LLM][ServiceProviders.OPENAI]
    assert config.model_fields["model"].default not in RETIRED_OPENAI_MODELS
