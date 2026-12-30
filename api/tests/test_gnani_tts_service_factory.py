import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pipecat.frames.frames import TTSAudioRawFrame
from pydantic import TypeAdapter
from websockets.protocol import State

from api.services.configuration.check_validity import UserConfigurationValidator
from api.services.configuration.options import (
    GNANI_TTS_LANGUAGES_BY_MODEL,
    GNANI_TTS_MODELS,
    GNANI_TTS_VOICES_V3,
    GNANI_TTS_VOICES_V25,
)
from api.services.configuration.registry import (
    GnaniTTSConfiguration,
    ServiceProviders,
    TTSConfig,
)
from api.services.pipecat.audio_config import AudioConfig
from api.services.pipecat.gnani_tts import (
    MAX_TEXT_CHARS,
    GnaniTTSService,
    GnaniTTSSettings,
)
from api.services.pipecat.service_factory import create_tts_service


def _audio_config(rate: int = 16000) -> AudioConfig:
    return AudioConfig(transport_in_sample_rate=rate, transport_out_sample_rate=rate)


def _gnani_config(**tts) -> SimpleNamespace:
    config = TypeAdapter(TTSConfig).validate_python(
        {"provider": "gnani", "api_key": "test-key", **tts}
    )
    return SimpleNamespace(tts=config)


def _service(**kwargs) -> GnaniTTSService:
    service = GnaniTTSService(api_key="test-key", sample_rate=16000, **kwargs)
    service._websocket = SimpleNamespace(state=State.OPEN, send=AsyncMock())
    return service


def test_gnani_tts_configuration_exposes_defaults_and_catalogs():
    config = GnaniTTSConfiguration(api_key="test-key")
    voice_schema = GnaniTTSConfiguration.model_json_schema()["properties"]["voice"]

    assert config.provider == ServiceProviders.GNANI
    assert config.model == "timbre-v3.0"
    assert config.voice == "Shivani"
    assert config.language == "hi-IN"
    assert GNANI_TTS_MODELS == ("timbre-v3.0", "timbre-v2.5")
    assert config.voice in GNANI_TTS_VOICES_V3
    assert len(GNANI_TTS_VOICES_V3) == 34
    assert len(GNANI_TTS_VOICES_V25) == 42
    assert voice_schema["model_options"]["timbre-v2.5"] == list(GNANI_TTS_VOICES_V25)
    assert "hi-en" in GNANI_TTS_LANGUAGES_BY_MODEL["timbre-v2.5"]
    assert "hi-en" not in GNANI_TTS_LANGUAGES_BY_MODEL["timbre-v3.0"]


def test_gnani_tts_config_parses_from_tts_union():
    user_config = _gnani_config(model="timbre-v2.5", voice="Pranav", language="en-IN")

    assert isinstance(user_config.tts, GnaniTTSConfiguration)
    assert user_config.tts.voice == "Pranav"


def test_gnani_tts_factory_builds_service_with_transport_rate():
    user_config = _gnani_config(voice="Arko", language="ta-IN")

    service = create_tts_service(user_config, _audio_config(rate=8000))

    assert isinstance(service, GnaniTTSService)
    assert service._api_key == "test-key"
    assert service._init_sample_rate == 8000
    assert service._settings.model == "timbre-v3.0"
    assert service._settings.voice == "Arko"
    assert service._settings.language == "ta-IN"


def test_gnani_tts_request_asks_for_raw_pcm_at_the_pipeline_rate():
    service = _service(
        settings=GnaniTTSSettings(model="timbre-v3.0", voice="Arko", language="en-IN")
    )
    service._sample_rate = 16000

    assert service._request("hello") == {
        "text": "hello",
        "voice": "Arko",
        "model": "timbre-v3.0",
        "language": "en-IN",
        "speed": 1.0,
        "audio_config": {
            "sample_rate": 16000,
            "encoding": "linear_pcm",
            "container": "raw",
        },
    }


@pytest.mark.asyncio
async def test_gnani_tts_run_tts_splits_text_over_the_request_limit():
    service = _service()
    service._sample_rate = 16000

    with patch.object(service, "start_tts_usage_metrics", new=AsyncMock()):
        async for _ in service.run_tts("a" * (MAX_TEXT_CHARS + 5), "ctx"):
            pass

    sent = [
        json.loads(c.args[0])["text"] for c in service._websocket.send.await_args_list
    ]
    assert [len(text) for text in sent] == [MAX_TEXT_CHARS, 5]


@pytest.mark.asyncio
async def test_gnani_tts_keeps_audio_aligned_to_16_bit_samples():
    service = _service()
    service._sample_rate = 16000
    frames = []

    async def capture(context_id, frame):
        frames.append(frame)

    def message(raw: bytes) -> str:
        return json.dumps(
            {
                "type": "audio",
                "data": {"audio": base64.b64encode(raw).decode(), "is_final": False},
            }
        )

    with (
        patch.object(service, "get_active_audio_context_id", return_value="ctx"),
        patch.object(service, "append_to_audio_context", side_effect=capture),
        patch.object(service, "stop_ttfb_metrics", new=AsyncMock()),
    ):
        await service._process_message(message(b"\x01\x02\x03"))
        await service._process_message(message(b"\x04\x05"))

    assert all(isinstance(frame, TTSAudioRawFrame) for frame in frames)
    assert [frame.audio for frame in frames] == [b"\x01\x02", b"\x03\x04"]
    assert service._pending_byte == b"\x05"


@pytest.mark.asyncio
async def test_gnani_tts_reports_server_errors_without_audio():
    service = _service()

    with (
        patch.object(service, "push_error", new=AsyncMock()) as push_error,
        patch.object(service, "stop_all_metrics", new=AsyncMock()),
    ):
        await service._process_message(
            json.dumps({"type": "error", "message": "Voice 'X' is not supported"})
        )

    assert "not supported" in push_error.await_args.kwargs["error_msg"]


def test_gnani_is_registered_for_key_validation():
    validator = UserConfigurationValidator()
    assert ServiceProviders.GNANI.value in validator._validator_map
