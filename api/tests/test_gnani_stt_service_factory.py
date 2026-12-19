import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pipecat.frames.frames import TranscriptionFrame
from pipecat.transcriptions.language import Language
from pydantic import TypeAdapter
from websockets.protocol import State

from api.services.configuration.check_validity import UserConfigurationValidator
from api.services.configuration.options import (
    GNANI_STT_LANGUAGES_V3,
    GNANI_STT_LANGUAGES_V25,
    GNANI_STT_MODELS,
)
from api.services.configuration.registry import (
    GnaniSTTConfiguration,
    ServiceProviders,
    STTConfig,
)
from api.services.pipecat.audio_config import AudioConfig
from api.services.pipecat.gnani_stt import (
    AUDIO_CHUNK_BYTES,
    GnaniSTTService,
    GnaniSTTSettings,
)
from api.services.pipecat.service_factory import (
    create_stt_service,
    stt_uses_external_turns,
)


def _audio_config(rate: int = 16000) -> AudioConfig:
    return AudioConfig(transport_in_sample_rate=rate, transport_out_sample_rate=rate)


def _gnani_config(**stt) -> SimpleNamespace:
    config = TypeAdapter(STTConfig).validate_python(
        {"provider": "gnani", "api_key": "test-key", **stt}
    )
    return SimpleNamespace(stt=config)


def _service(**kwargs) -> GnaniSTTService:
    service = GnaniSTTService(api_key="test-key", sample_rate=16000, **kwargs)
    service._websocket = SimpleNamespace(state=State.OPEN, send=AsyncMock())
    return service


def test_gnani_stt_configuration_exposes_defaults_and_languages():
    config = GnaniSTTConfiguration(api_key="test-key")
    language_schema = GnaniSTTConfiguration.model_json_schema()["properties"][
        "language"
    ]

    assert config.provider == ServiceProviders.GNANI
    assert config.model == "prisma-v2.5"
    assert config.language == "hi-IN"
    assert GNANI_STT_MODELS == ("prisma-v2.5", "prisma-v3.0")
    assert language_schema["model_options"] == {
        "prisma-v2.5": list(GNANI_STT_LANGUAGES_V25),
        "prisma-v3.0": list(GNANI_STT_LANGUAGES_V3),
    }
    assert "indic-auto" not in GNANI_STT_LANGUAGES_V25
    assert "indic-auto" in GNANI_STT_LANGUAGES_V3


def test_gnani_stt_config_parses_from_stt_union():
    user_config = _gnani_config(model="prisma-v3.0", language="indic-auto")

    assert isinstance(user_config.stt, GnaniSTTConfiguration)
    assert user_config.stt.model == "prisma-v3.0"
    assert user_config.stt.language == "indic-auto"


def test_gnani_stt_factory_builds_service_with_local_turns():
    user_config = _gnani_config(model="prisma-v3.0", language="en-IN")

    assert not stt_uses_external_turns(user_config)

    service = create_stt_service(user_config, _audio_config())

    assert isinstance(service, GnaniSTTService)
    assert service._api_key == "test-key"
    assert service.sample_rate == 0  # resolved on setup
    assert service._settings.model == "prisma-v3.0"
    assert service._settings.language == "en-IN"


def test_gnani_stt_factory_passes_transport_sample_rate():
    user_config = _gnani_config()

    with patch("api.services.pipecat.service_factory.GnaniSTTService") as stt_service:
        create_stt_service(user_config, _audio_config(rate=8000))

    kwargs = stt_service.call_args.kwargs
    assert kwargs["api_key"] == "test-key"
    assert kwargs["sample_rate"] == 8000
    assert kwargs["settings"].model == "prisma-v2.5"
    assert kwargs["settings"].language == "hi-IN"


def test_gnani_stt_handshake_headers_carry_settings():
    service = GnaniSTTService(
        api_key="test-key",
        sample_rate=8000,
        settings=GnaniSTTSettings(model="prisma-v3.0", language="indic-auto"),
    )
    service._sample_rate = 8000

    headers = service._handshake_headers()

    assert headers["x-api-key-id"] == "test-key"
    assert headers["model"] == "prisma-v3.0"
    assert headers["language_code"] == "indic-auto"
    assert headers["x-sample-rate"] == "8000"
    assert headers["x-idle-timeout-sec"] == "900"


def test_gnani_stt_resamples_unsupported_input_rates():
    service = GnaniSTTService(api_key="test-key")

    service._sample_rate = 24000
    assert service.send_sample_rate == 16000
    service._sample_rate = 48000
    assert service.send_sample_rate == 48000


@pytest.mark.asyncio
async def test_gnani_stt_sends_audio_in_fixed_size_frames():
    service = _service()

    for _ in range(3):
        async for _ in service.run_stt(bytes(640)):
            pass

    sent = [call.args[0] for call in service._websocket.send.await_args_list]
    assert [len(chunk) for chunk in sent] == [AUDIO_CHUNK_BYTES]
    assert len(service._audio_buffer) == 3 * 640 - AUDIO_CHUNK_BYTES


@pytest.mark.asyncio
async def test_gnani_stt_commit_pads_tail_and_requests_finalize():
    service = _service()
    async for _ in service.run_stt(bytes(300)):
        pass

    await service._commit()

    audio, command = [call.args[0] for call in service._websocket.send.await_args_list]
    assert len(audio) == AUDIO_CHUNK_BYTES
    assert json.loads(command) == {"type": "commit"}
    assert service._finalize_requested is True
    assert not service._audio_buffer


@pytest.mark.asyncio
@pytest.mark.parametrize("message_type", ["transcript", "final_transcript"])
async def test_gnani_stt_pushes_final_transcript(message_type):
    service = _service(settings=GnaniSTTSettings(language="hi-IN"))
    service.request_finalize()
    pushed = []

    async def capture(frame, direction=None):
        pushed.append(frame)

    with (
        patch.object(service, "push_frame", side_effect=capture),
        patch.object(service, "emit_stt_usage_metrics", new=AsyncMock()),
    ):
        await service._process_message(
            json.dumps(
                {
                    "type": message_type,
                    "text": " नमस्ते ",
                    "detected_language_code": "hi-IN",
                    "is_final": True,
                }
            )
        )

    [frame] = pushed
    assert isinstance(frame, TranscriptionFrame)
    assert frame.text == "नमस्ते"
    assert frame.language == Language.HI_IN
    assert frame.finalized is True


@pytest.mark.asyncio
async def test_gnani_stt_language_update_is_sent_to_open_session():
    service = _service()

    await service._update_settings(GnaniSTTSettings(language="ta-IN"))

    [call] = service._websocket.send.await_args_list
    assert json.loads(call.args[0]) == {
        "type": "update_settings",
        "language_code": "ta-IN",
    }


@pytest.mark.asyncio
async def test_gnani_stt_model_update_reconnects():
    service = _service()

    with patch.object(service, "_request_reconnect", new=AsyncMock()) as reconnect:
        await service._update_settings(GnaniSTTSettings(model="prisma-v3.0"))

    reconnect.assert_awaited_once()


def test_gnani_is_registered_for_key_validation():
    validator = UserConfigurationValidator()
    assert ServiceProviders.GNANI.value in validator._validator_map


@pytest.mark.parametrize("status_code", [200, 403])
def test_gnani_key_validation_accepts_valid_and_out_of_scope_keys(status_code):
    validator = UserConfigurationValidator()
    with patch("api.services.configuration.check_validity.httpx.get") as mock_get:
        mock_get.return_value.status_code = status_code
        assert validator._check_gnani_api_key("prisma-v2.5", "gnani-key") is True

    assert mock_get.call_args.args[0] == "https://api.vachana.ai/stt/v3/batch/jobs"
    assert mock_get.call_args.kwargs["headers"] == {"X-API-Key-ID": "gnani-key"}


def test_gnani_key_validation_rejects_bad_key():
    validator = UserConfigurationValidator()
    with patch("api.services.configuration.check_validity.httpx.get") as mock_get:
        mock_get.return_value.status_code = 401
        with pytest.raises(ValueError, match="Invalid Gnani API key"):
            validator._check_gnani_api_key("prisma-v2.5", "bad-key")


def test_gnani_key_validation_reports_unexpected_status():
    validator = UserConfigurationValidator()
    with patch("api.services.configuration.check_validity.httpx.get") as mock_get:
        mock_get.return_value.status_code = 500
        with pytest.raises(ValueError, match="returned an error"):
            validator._check_gnani_api_key("prisma-v2.5", "gnani-key")


def test_gnani_key_is_checked_once_when_the_same_key_is_reused():
    validator = UserConfigurationValidator()
    with patch("api.services.configuration.check_validity.httpx.get") as mock_get:
        mock_get.return_value.status_code = 200
        assert validator._check_gnani_api_key("gnani", "gnani-key") is True
        assert validator._check_gnani_api_key("gnani", "gnani-key") is True
    assert mock_get.call_count == 1


def test_gnani_key_validation_retries_a_rate_limit():
    validator = UserConfigurationValidator()
    limited = type("Response", (), {"status_code": 429})()
    accepted = type("Response", (), {"status_code": 200})()
    with (
        patch("api.services.configuration.check_validity.httpx.get") as mock_get,
        patch("api.services.configuration.check_validity.time.sleep") as sleep,
    ):
        mock_get.side_effect = [limited, accepted]
        assert validator._check_gnani_api_key("gnani", "gnani-key") is True
    sleep.assert_called_once_with(1.1)
    assert mock_get.call_count == 2
