import json
from types import SimpleNamespace
from unittest.mock import Mock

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


def test_stage_enriches_only_its_own_response():
    service = ManagedVoiceDemoService(managed_config(), None, keyterms=[], min_words=1)
    generation = Mock()
    service._tracing_enabled = True
    service._trace_responses["r1"] = (object(), generation, "LLM-Agent")
    event = dict(
        type="dograh.trace.stage",
        stage="llm",
        response_id="r1",
        model="upstream",
        start_ns=100,
        end_ns=300,
        first_chunk_ns=200,
        last_chunk_ns=250,
        input='{"messages":[]}',
        output='[{"role":"assistant"}]',
    )
    service._handle_unknown_server_event(json.dumps({**event, "response_id": "stale"}))
    generation.update_name.assert_not_called()
    service._handle_unknown_server_event(json.dumps(event))
    generation.update_name.assert_called_once_with("llm-agent")
    generation.set_attribute.assert_any_call("gen_ai.response.model", "upstream")
    generation.set_attribute.assert_any_call(
        "langfuse.observation.input", event["input"]
    )
    generation.end.assert_not_called()  # The native response handler owns usage and span end.
