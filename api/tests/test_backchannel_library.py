"""Prepare real synthesized clips with isolated voice, locale and tenant caches."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from pipecat.tests.mock_tts_service import MockTTSService

from api.schemas.ai_model_configuration import EffectiveAIModelConfiguration
from api.schemas.backchannel import BackchannelConfiguration
from api.services.configuration.registry import (
    CartesiaTTSConfiguration,
    GoogleTTSConfiguration,
)
from api.services.pipecat import backchannel_library as library


@pytest.fixture(autouse=True)
def empty_cache():
    library._libraries.clear()
    yield
    library._libraries.clear()
    assert not library._preparation_locks


def model_config(voice="voice-a"):
    return EffectiveAIModelConfiguration(
        tts=CartesiaTTSConfiguration(api_key="test-key", voice=voice)
    )


@pytest.mark.parametrize("sample_rate", [8000, 16000, 24000])
async def test_synthesizes_and_reuses_only_same_tenant_voice_and_locale(
    monkeypatch, sample_rate
):
    created = []

    def create(config, *_args, **_kwargs):
        created.append(config.tts)
        return MockTTSService(
            mock_audio_data=np.full(3200, 1000, dtype="<i2").tobytes(), frame_delay=0
        )

    monkeypatch.setattr(library, "create_tts_service", create)
    config = BackchannelConfiguration(
        enabled=True, languages=[{"language": "it-IT", "phrases": ["Mh."]}]
    )
    audio = SimpleNamespace(transport_out_sample_rate=sample_rate)
    models = model_config()
    llm = SimpleNamespace(run_inference=AsyncMock())
    first = await library.prepare_library(config, models, audio, 1, llm)
    assert len(first) == 1
    assert 0.19 <= len(first[0].audio) / (2 * sample_rate) <= 0.21
    assert await library.prepare_library(config, models, audio, 1, llm) is first
    assert len(created) == 1
    assert created[0].language == "it"
    assert models.tts.language == "en"
    await library.prepare_library(config, models, audio, 2, llm)
    await library.prepare_library(config, model_config("voice-b"), audio, 1, llm)
    german = config.model_copy(
        update={
            "languages": [config.languages[0].model_copy(update={"language": "de-DE"})]
        }
    )
    await library.prepare_library(german, models, audio, 1, llm)
    assert len(created) == 4
    assert created[-1].language == "de"
    llm.run_inference.assert_not_awaited()


def test_full_locale_synthesis_does_not_mutate_google_voice():
    models = EffectiveAIModelConfiguration(tts=GoogleTTSConfiguration())
    adjusted = library.synthesis_config(models, "it-IT")
    assert adjusted.tts.language == "it-IT"
    assert adjusted.tts.voice == models.tts.voice
    assert models.tts.language == "en-US"


async def test_generation_failure_does_not_discard_other_language(monkeypatch):
    monkeypatch.setattr(
        library,
        "create_tts_service",
        lambda *_args, **_kwargs: MockTTSService(
            mock_audio_data=np.full(3200, 1000, dtype="<i2").tobytes(),
            frame_delay=0,
        ),
    )
    llm = SimpleNamespace(
        run_inference=AsyncMock(side_effect=["bad JSON", '{"phrases": ["Mhm."]}'])
    )
    config = BackchannelConfiguration(
        enabled=True, languages=[{"language": "it"}, {"language": "de"}]
    )
    clips = await library.prepare_library(
        config, model_config(), SimpleNamespace(transport_out_sample_rate=16000), 1, llm
    )
    assert [(clip.language, clip.text) for clip in clips] == [("de", "Mhm.")]
    assert llm.run_inference.await_count == 2


async def test_concurrent_calls_coalesce_and_cancellation_releases_waiter(monkeypatch):
    started = asyncio.Event()
    attempts = 0

    async def synthesize(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        library, "create_tts_service", lambda *_args, **_kwargs: object()
    )
    monkeypatch.setattr(library, "synthesize_speech", synthesize)
    config = BackchannelConfiguration(
        enabled=True, languages=[{"language": "it", "phrases": ["Mh."]}]
    )
    args = (
        config,
        model_config(),
        SimpleNamespace(transport_out_sample_rate=16000),
        1,
        None,
    )
    first = asyncio.create_task(library.prepare_library(*args))
    second = asyncio.create_task(library.prepare_library(*args))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert attempts == 1
        started.clear()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await asyncio.wait_for(started.wait(), 1)
        assert attempts == 2
    finally:
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
    assert not library._preparation_locks
    assert not library._libraries
