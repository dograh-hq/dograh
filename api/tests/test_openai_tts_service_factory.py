from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pipecat.services.openai._constants import OPENAI_SAMPLE_RATE

from api.services.configuration.registry import ServiceProviders
from api.services.pipecat.service_factory import create_tts_service


def test_create_openai_tts_service_uses_openai_pcm_sample_rate():
    user_config = SimpleNamespace(
        tts=SimpleNamespace(
            provider=ServiceProviders.OPENAI.value,
            api_key="test-key",
            model="gpt-4o-mini-tts",
            voice="alloy",
            base_url=None,
        )
    )
    audio_config = SimpleNamespace(
        transport_out_sample_rate=16000,
        transport_in_sample_rate=16000,
    )

    with patch("api.services.pipecat.service_factory.OpenAITTSService") as mock_service:
        create_tts_service(user_config, audio_config)

    assert mock_service.call_count == 1
    kwargs = mock_service.call_args.kwargs
    assert kwargs["sample_rate"] == OPENAI_SAMPLE_RATE
    assert kwargs["settings"].model == "gpt-4o-mini-tts"


@pytest.mark.parametrize(
    ("voice", "expected"),
    [("coral", "coral"), ("not-a-voice", "alloy"), (None, "alloy")],
)
def test_create_openai_tts_service_passes_configured_voice(voice, expected):
    user_config = SimpleNamespace(
        tts=SimpleNamespace(
            provider=ServiceProviders.OPENAI.value,
            api_key="test-key",
            model="gpt-4o-mini-tts",
            voice=voice,
            base_url=None,
        )
    )

    with (
        patch("api.services.pipecat.service_factory.OpenAITTSService") as mock_service,
        patch("api.services.pipecat.service_factory.logger.warning") as mock_warning,
    ):
        create_tts_service(
            user_config, SimpleNamespace(transport_out_sample_rate=16000)
        )

    assert mock_service.call_args.kwargs["settings"].voice == expected
    # Only an unknown name is worth a warning; an unset voice is not.
    assert mock_warning.called == (voice == "not-a-voice")
