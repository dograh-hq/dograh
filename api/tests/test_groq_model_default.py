from api.services.configuration.registry import GROQ_MODELS, GroqLLMService


def test_groq_default_model_is_available_to_free_and_developer_tiers():
    assert GroqLLMService.model_fields["model"].default == "openai/gpt-oss-120b"
    assert "openai/gpt-oss-120b" in GROQ_MODELS
    assert "llama-3.3-70b-versatile" not in GROQ_MODELS
