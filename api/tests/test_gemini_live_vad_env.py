from types import SimpleNamespace

import pytest
from pipecat.services.google.gemini_live.llm import EndSensitivity, StartSensitivity

from api.services.configuration.registry import GoogleRealtimeLLMConfiguration
from api.services.pipecat.service_factory import create_realtime_llm_service

VAD_ENV = (
    "GEMINI_LIVE_START_SENSITIVITY",
    "GEMINI_LIVE_END_SENSITIVITY",
    "GEMINI_LIVE_SILENCE_DURATION_MS",
    "GEMINI_LIVE_PREFIX_PADDING_MS",
)


@pytest.fixture(autouse=True)
def _clear_vad_env(monkeypatch):
    for name in VAD_ENV:
        monkeypatch.setattr(f"api.constants.{name}", "")


def _service():
    config = GoogleRealtimeLLMConfiguration(
        api_key="test-api-key", model="gemini-3.1-flash-live-preview", voice="Puck"
    )
    user_config = SimpleNamespace(realtime=config)
    audio = SimpleNamespace(
        transport_out_sample_rate=24000, transport_in_sample_rate=16000
    )
    return create_realtime_llm_service(user_config, audio)


def test_gemini_live_keeps_default_vad_without_env():
    assert not _service()._settings.vad


def test_gemini_live_vad_comes_from_env(monkeypatch):
    monkeypatch.setattr("api.constants.GEMINI_LIVE_END_SENSITIVITY", "high")
    monkeypatch.setattr("api.constants.GEMINI_LIVE_START_SENSITIVITY", "LOW")
    monkeypatch.setattr("api.constants.GEMINI_LIVE_SILENCE_DURATION_MS", "800")

    vad = _service()._settings.vad

    assert vad.end_sensitivity == EndSensitivity.END_SENSITIVITY_HIGH
    assert vad.start_sensitivity == StartSensitivity.START_SENSITIVITY_LOW
    assert vad.silence_duration_ms == 800
    assert vad.prefix_padding_ms is None


def test_gemini_live_ignores_invalid_values(monkeypatch):
    # A typo in the server settings must not take every call down.
    monkeypatch.setattr("api.constants.GEMINI_LIVE_END_SENSITIVITY", "medium")
    monkeypatch.setattr("api.constants.GEMINI_LIVE_SILENCE_DURATION_MS", "0.8s")
    assert not _service()._settings.vad
