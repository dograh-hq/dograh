from types import SimpleNamespace

import pytest
from google.auth.credentials import AnonymousCredentials
from pipecat.services.google.gemini_live.llm import EndSensitivity, StartSensitivity

from api.services.configuration.registry import (
    GoogleRealtimeLLMConfiguration,
    GoogleVertexRealtimeLLMConfiguration,
)
from api.services.pipecat import service_factory
from api.services.pipecat.realtime.gemini_live_vertex import (
    DograhGeminiLiveVertexLLMService,
)
from api.services.pipecat.service_factory import create_realtime_llm_service

VAD_ENV = (
    "GEMINI_LIVE_START_SENSITIVITY",
    "GEMINI_LIVE_END_SENSITIVITY",
    "GEMINI_LIVE_SILENCE_DURATION_MS",
    "GEMINI_LIVE_PREFIX_PADDING_MS",
)
AUDIO = SimpleNamespace(transport_out_sample_rate=24000, transport_in_sample_rate=16000)


@pytest.fixture(autouse=True)
def _clear_vad_env(monkeypatch):
    for name in VAD_ENV:
        monkeypatch.setattr(f"api.constants.{name}", "")


def _set(monkeypatch, **values):
    for name, value in values.items():
        monkeypatch.setattr(f"api.constants.{name}", value)


def _service():
    config = GoogleRealtimeLLMConfiguration(
        api_key="test-api-key", model="gemini-3.1-flash-live-preview", voice="Puck"
    )
    return create_realtime_llm_service(SimpleNamespace(realtime=config), AUDIO)


def _vertex_service(monkeypatch):
    monkeypatch.setattr(
        DograhGeminiLiveVertexLLMService,
        "_get_credentials",
        staticmethod(lambda _credentials, _credentials_path: AnonymousCredentials()),
    )
    config = GoogleVertexRealtimeLLMConfiguration(
        project_id="test-proj",
        location="us-central1",
        model="google/gemini-live-2.5-flash-native-audio",
        voice="Charon",
    )
    return create_realtime_llm_service(SimpleNamespace(realtime=config), AUDIO)


def test_gemini_live_keeps_default_vad_without_env():
    assert not _service()._settings.vad


def test_gemini_live_vad_comes_from_env(monkeypatch):
    _set(
        monkeypatch,
        GEMINI_LIVE_END_SENSITIVITY="high",
        GEMINI_LIVE_START_SENSITIVITY="LOW",
        GEMINI_LIVE_SILENCE_DURATION_MS="800",
        GEMINI_LIVE_PREFIX_PADDING_MS="20",
    )

    vad = _service()._settings.vad

    assert vad.end_sensitivity == EndSensitivity.END_SENSITIVITY_HIGH
    assert vad.start_sensitivity == StartSensitivity.START_SENSITIVITY_LOW
    assert vad.silence_duration_ms == 800
    assert vad.prefix_padding_ms == 20


def test_gemini_live_vertex_vad_comes_from_env(monkeypatch):
    _set(
        monkeypatch,
        GEMINI_LIVE_END_SENSITIVITY="high",
        GEMINI_LIVE_SILENCE_DURATION_MS="800",
    )

    vad = _vertex_service(monkeypatch)._settings.vad

    assert vad.end_sensitivity == EndSensitivity.END_SENSITIVITY_HIGH
    assert vad.silence_duration_ms == 800
    assert vad.start_sensitivity is None


@pytest.mark.parametrize(
    "name, value",
    [
        ("GEMINI_LIVE_START_SENSITIVITY", "medium"),
        ("GEMINI_LIVE_END_SENSITIVITY", "medium"),
        ("GEMINI_LIVE_SILENCE_DURATION_MS", "0.8s"),
        ("GEMINI_LIVE_PREFIX_PADDING_MS", "²"),
    ],
)
def test_gemini_live_ignores_invalid_values_with_a_warning(monkeypatch, name, value):
    # A typo in the server settings must not take every call down.
    warnings = []
    monkeypatch.setattr(service_factory.logger, "warning", warnings.append)
    _set(monkeypatch, **{name: value})

    assert not _service()._settings.vad
    assert any(name in message for message in warnings)
