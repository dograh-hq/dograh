"""The Vertex realtime default and its model list must not name a retired model.

Google retires ``gemini-live-2.5-flash-native-audio`` on Vertex AI on
2026-12-13; requests that name it fail afterwards. A default that points at it
breaks every Vertex realtime configuration created without an explicit model.
"""

from types import SimpleNamespace

from google.auth.credentials import AnonymousCredentials

from api.services.configuration.options import GOOGLE_VERTEX_REALTIME_MODELS
from api.services.configuration.registry import GoogleVertexRealtimeLLMConfiguration
from api.services.pipecat.realtime.gemini_live_vertex import (
    DograhGeminiLiveVertexLLMService,
)
from api.services.pipecat.service_factory import create_realtime_llm_service

RETIRED_MODEL = "google/gemini-live-2.5-flash-native-audio"


def test_vertex_realtime_default_is_not_retired():
    default = GoogleVertexRealtimeLLMConfiguration.model_fields["model"].default
    assert default != RETIRED_MODEL


def test_vertex_realtime_models_exclude_retired_and_include_default():
    default = GoogleVertexRealtimeLLMConfiguration.model_fields["model"].default
    assert RETIRED_MODEL not in GOOGLE_VERTEX_REALTIME_MODELS
    assert default in GOOGLE_VERTEX_REALTIME_MODELS


def test_default_vertex_realtime_uses_supported_endpoint(monkeypatch):
    # Exercise the real factory, Pipecat service and SDK URL selection, without
    # authenticating or opening a connection to Google.
    monkeypatch.setattr(
        DograhGeminiLiveVertexLLMService,
        "_get_credentials",
        staticmethod(lambda _credentials, _credentials_path: AnonymousCredentials()),
    )
    config = GoogleVertexRealtimeLLMConfiguration(project_id="test-project")
    service = create_realtime_llm_service(
        SimpleNamespace(realtime=config),
        SimpleNamespace(
            transport_out_sample_rate=24000, transport_in_sample_rate=16000
        ),
    )
    try:
        assert service._settings.model == "google/gemini-3.8-live"
        assert service._client._api_client._http_options.base_url == (
            "https://us-central1-aiplatform.googleapis.com/"
        )
        assert service._resolved_thinking_config() is None
    finally:
        service._client.close()


def test_explicit_saved_vertex_realtime_config_is_preserved():
    config = GoogleVertexRealtimeLLMConfiguration.model_validate(
        {"project_id": "test-project", "model": RETIRED_MODEL, "location": "eu"}
    )
    restored = GoogleVertexRealtimeLLMConfiguration.model_validate_json(
        config.model_dump_json()
    )
    assert restored.model == RETIRED_MODEL
    assert restored.location == "eu"


def test_realtime_schema_offers_supported_default_location():
    schema = GoogleVertexRealtimeLLMConfiguration.model_json_schema()["properties"][
        "location"
    ]
    assert schema["default"] == "us-central1"
    assert schema["default"] in schema["examples"]
    assert "global" not in schema["examples"]
