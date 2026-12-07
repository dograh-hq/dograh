import json
from types import SimpleNamespace

import pytest

from api.schemas.ai_model_configuration import EffectiveAIModelConfiguration
from api.services.pipecat.realtime.managed import (
    ManagedVoiceDemoService,
    use_managed_voice_demo,
)


def managed_config():
    selection = {"provider": "dograh", "api_key": "test-key"}
    return EffectiveAIModelConfiguration.model_validate(
        {
            "llm": selection,
            "stt": selection,
            "tts": {**selection, "voice": "test-voice"},
        }
    )


def test_trial_only_selects_supported_opted_in_workflows(monkeypatch):
    config = managed_config()
    definition = SimpleNamespace(
        workflow_configurations={}, workflow_json={"nodes": []}
    )
    monkeypatch.delenv("DOGRAH_MPS_REALTIME_DEMO", raising=False)
    assert not use_managed_voice_demo(config, "MPS Demo Voice", definition)
    monkeypatch.setenv("DOGRAH_MPS_REALTIME_DEMO", "1")
    assert not use_managed_voice_demo(config, "My agent", definition)
    assert use_managed_voice_demo(config, "MPS Demo Voice", definition)
    assert not config.is_realtime
    definition.workflow_json["nodes"] = [{"data": {"tool_uuids": ["custom-tool"]}}]
    assert not use_managed_voice_demo(config, "MPS Demo Voice", definition)
    definition.workflow_json["nodes"] = []
    config.tts.api_key = "another-connection"
    assert not use_managed_voice_demo(config, "MPS Demo Voice", definition)
    config.tts = None
    assert not use_managed_voice_demo(config, "MPS Demo Voice", definition)


@pytest.mark.asyncio
async def test_session_carries_managed_configuration_and_authorized_run():
    config = managed_config()
    config.stt.language = "en-US"
    config.stt.language_hints = ["fr", "en"]
    service = ManagedVoiceDemoService(
        config, "run-correlation", keyterms=["Dograh"], min_words=2
    )
    headers = await service._auth_headers()
    assert json.loads(headers["X-Dograh-Run"]) == {
        "correlation_id": "run-correlation",
        "mps_billing_version": "2",
    }
    options = json.loads(headers["X-Dograh-Voice"])
    assert options["languages"] == ["en", "fr"]
    assert (options["voice"], options["tier"], options["keyterms"]) == (
        "test-voice",
        "default",
        ["Dograh"],
    )
