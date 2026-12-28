import base64
import io
import json
import wave
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import websockets
from pipecat.services.openai._constants import OPENAI_SAMPLE_RATE

from api.services.configuration.registry import (
    OPENAI_TTS_DEFAULT_MODEL,
    ServiceProviders,
)
from api.services.pipecat.service_factory import create_tts_service
from api.services.pipecat.speech_synthesis import synthesize_speech

FACTORY = "api.services.pipecat.service_factory"


def _config(*, model=OPENAI_TTS_DEFAULT_MODEL, voice="alloy", base_url=None):
    return SimpleNamespace(
        tts=SimpleNamespace(
            provider=ServiceProviders.OPENAI.value,
            api_key="test-key",
            model=model,
            voice=voice,
            base_url=base_url,
        )
    )


AUDIO_CONFIG = SimpleNamespace(
    transport_out_sample_rate=16000, transport_in_sample_rate=16000
)


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (None, "wss://api.openai.com/v1/realtime"),
        ("https://api.openai.com/v1", "wss://api.openai.com/v1/realtime"),
        ("https://eu.api.openai.com/v1", "wss://eu.api.openai.com/v1/realtime"),
    ],
)
@pytest.mark.parametrize("saved_model", ["gpt-4o-mini-tts", "tts-1", None])
def test_openai_speech_uses_the_realtime_api(base_url, expected, saved_model):
    with patch(f"{FACTORY}.OpenAIRealtimeTTSService") as mock_service:
        create_tts_service(_config(model=saved_model, base_url=base_url), AUDIO_CONFIG)

    kwargs = mock_service.call_args.kwargs
    assert kwargs["base_url"] == expected
    # OpenAI shuts the Speech API models down, so saved ones must not be sent.
    assert kwargs["settings"].model == OPENAI_TTS_DEFAULT_MODEL


def test_openai_speech_keeps_a_chosen_realtime_model():
    with patch(f"{FACTORY}.OpenAIRealtimeTTSService") as mock_service:
        create_tts_service(_config(model="gpt-realtime-2.1"), AUDIO_CONFIG)

    assert mock_service.call_args.kwargs["settings"].model == "gpt-realtime-2.1"


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("my-model", "my-model"),
        # Nobody chose a model, so the Realtime default must not reach the server.
        (OPENAI_TTS_DEFAULT_MODEL, "gpt-4o-mini-tts"),
    ],
)
def test_custom_base_url_keeps_the_speech_api(model, expected):
    url = "https://tts.example.com/v1"
    with (
        patch(f"{FACTORY}._validate_runtime_service_url"),
        patch(f"{FACTORY}.OpenAITTSService") as mock_service,
    ):
        create_tts_service(
            _config(model=model, voice="nova", base_url=url), AUDIO_CONFIG
        )

    kwargs = mock_service.call_args.kwargs
    assert kwargs["base_url"] == url
    assert kwargs["sample_rate"] == OPENAI_SAMPLE_RATE
    assert kwargs["settings"].model == expected
    assert kwargs["settings"].voice == "nova"


@pytest.mark.parametrize(
    ("voice", "expected"),
    [
        ("coral", "coral"),
        ("not-a-voice", "alloy"),
        (None, "alloy"),
        ("fable", "alloy"),
        ("nova", "alloy"),
        ("onyx", "alloy"),
    ],
)
def test_create_openai_tts_service_passes_configured_voice(voice, expected):
    with (
        patch(f"{FACTORY}.OpenAIRealtimeTTSService") as mock_service,
        patch(f"{FACTORY}.logger.warning") as mock_warning,
    ):
        create_tts_service(_config(voice=voice), AUDIO_CONFIG)

    assert mock_service.call_args.kwargs["settings"].voice == expected
    # Only a voice that has to be replaced is worth a warning; an unset one is not.
    assert mock_warning.called == (voice not in ("coral", None))


@pytest.mark.asyncio
@pytest.mark.parametrize("sample_rate", [8000, 16000, 24000])
async def test_saved_openai_config_still_speaks(sample_rate):
    """A configuration saved with the old model produces audio over the socket."""
    pcm = b"\x01\x00" * 24000  # 1 s at the API's 24 kHz
    seen = {}

    async def realtime_server(ws):
        seen["path"] = ws.request.path
        async for raw in ws:
            event = json.loads(raw)
            if event["type"] != "response.create":
                continue
            response = event["response"]
            seen["text"] = response["input"][0]["content"][0]["text"]
            seen["voice"] = response["audio"]["output"]["voice"]
            for message in (
                {
                    "type": "response.created",
                    "response": {"id": "r1", "metadata": response["metadata"]},
                },
                {
                    "type": "response.output_audio.delta",
                    "response_id": "r1",
                    "delta": base64.b64encode(pcm).decode(),
                },
                {
                    "type": "response.done",
                    "response": {"id": "r1", "status": "completed"},
                },
            ):
                await ws.send(json.dumps(message))

    async with websockets.serve(realtime_server, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with patch(
            f"{FACTORY}._openai_realtime_tts_url",
            return_value=f"ws://127.0.0.1:{port}/v1/realtime",
        ):
            tts = create_tts_service(
                _config(model="gpt-4o-mini-tts", voice="sage"), AUDIO_CONFIG
            )
        audio = await synthesize_speech(
            tts, "Hello there.", sample_rate=sample_rate, timeout=10
        )

    assert seen == {
        "path": f"/v1/realtime?model={OPENAI_TTS_DEFAULT_MODEL}",
        "text": "Hello there.",
        "voice": "sage",
    }
    with wave.open(io.BytesIO(audio)) as wav:
        assert wav.getframerate() == sample_rate
        # The wrong rate would change the speed: 1 s of speech must last 1 s.
        assert wav.getnframes() / sample_rate == pytest.approx(1, abs=0.1)
