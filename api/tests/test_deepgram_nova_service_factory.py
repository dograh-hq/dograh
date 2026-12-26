from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from api.services.configuration.registry import (
    DeepgramSTTConfiguration,
    ServiceProviders,
)
from api.services.pipecat.audio_config import AudioConfig
from api.services.pipecat.service_factory import create_stt_service


def _nova_settings(stt):
    audio_config = AudioConfig(
        transport_in_sample_rate=8000,
        transport_out_sample_rate=8000,
    )
    with patch("api.services.pipecat.service_factory.DeepgramSTTService") as service:
        create_stt_service(SimpleNamespace(stt=stt), audio_config)
    return service.call_args.kwargs["settings"]


def test_nova_keeps_100_ms_endpointing_when_unset():
    assert _nova_settings(DeepgramSTTConfiguration(api_key="k")).endpointing == 100


def test_nova_keeps_100_ms_endpointing_for_configs_without_the_field():
    stt = SimpleNamespace(
        provider=ServiceProviders.DEEPGRAM.value,
        api_key="k",
        model="nova-3-general",
        language="it",
    )
    assert _nova_settings(stt).endpointing == 100


def test_nova_sends_configured_endpointing():
    stt = DeepgramSTTConfiguration(api_key="k", endpointing_ms=400)
    assert _nova_settings(stt).endpointing == 400


@pytest.mark.parametrize("value", [10, 2000])
def test_endpointing_range_includes_its_bounds(value):
    stt = DeepgramSTTConfiguration(api_key="k", endpointing_ms=value)
    assert _nova_settings(stt).endpointing == value


@pytest.mark.parametrize("value", [9, 2001])
def test_endpointing_outside_supported_range_is_rejected(value):
    with pytest.raises(ValidationError, match="endpointing_ms"):
        DeepgramSTTConfiguration(api_key="k", endpointing_ms=value)


def test_endpointing_is_offered_only_for_nova_models():
    schema = DeepgramSTTConfiguration.model_json_schema()["properties"][
        "endpointing_ms"
    ]
    assert schema["visible_for_models"] == ["nova-3-general", "nova-3-medical"]
