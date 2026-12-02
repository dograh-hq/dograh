"""Bounded, tenant/voice/configuration-scoped preparation of listening clips."""

import asyncio
import hashlib
import io
import json
import time
import wave
from collections import OrderedDict
from contextlib import asynccontextmanager

from loguru import logger

from api.schemas.backchannel import BackchannelLanguage
from api.services.pipecat.backchannel_mixer import ListeningClip
from api.services.pipecat.service_factory import create_tts_service
from api.services.pipecat.speech_synthesis import synthesize_speech
from pipecat.processors.aggregators.llm_context import LLMContext

# Per-worker cache. Credentials are only part of a digest, never retained as keys.
# Eviction bounds PCM memory; a failed preparation is retried on a later call.
_libraries: OrderedDict[str, tuple[float, list[ListeningClip]]] = OrderedDict()
_preparation_locks: dict[str, tuple[asyncio.Lock, int]] = {}


@asynccontextmanager
async def preparation_slot(key):
    lock, users = _preparation_locks.get(key, (asyncio.Lock(), 0))
    _preparation_locks[key] = (lock, users + 1)
    try:
        async with lock:
            yield
    finally:
        _, users = _preparation_locks[key]
        if users == 1:
            del _preparation_locks[key]
        else:
            _preparation_locks[key] = (lock, users - 1)


def synthesis_config(user_config, language):
    """Use the library's language without changing the live call's voice settings.

    Registry TTS language defaults describe the provider's code format (BCP-47
    or base language). Providers without a language setting detect it from text.
    The selected voice must still support that language.
    """
    field = type(user_config.tts).model_fields.get("language")
    if field is None:
        return user_config
    code = language if "-" in str(field.default) else language.split("-")[0]
    tts = user_config.tts.model_copy(update={"language": code})
    return user_config.model_copy(update={"tts": tts})


def decode_clip(wav_bytes: bytes, sample_rate: int) -> bytes:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (
            sample_rate,
            1,
            2,
        ):
            raise ValueError(
                "Backchannel synthesis must return mono PCM16 at the call rate"
            )
        pcm = wav.readframes(wav.getnframes())
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2")
    audible = np.flatnonzero(np.abs(samples.astype(np.int32)) > 100)
    if not len(audible):
        raise ValueError("Backchannel synthesis was silent")
    # Keep a little padding, but do not cut spoken words to force a duration.
    margin = sample_rate // 50
    samples = samples[max(0, audible[0] - margin) : audible[-1] + margin + 1]
    if not 0.08 <= len(samples) / sample_rate <= 1.0:
        raise ValueError("Backchannel audio must last between 80 ms and one second")
    return samples.tobytes()


async def prepare_library(
    config, user_config, audio_config, organization_id, llm, correlation_id=None
):
    identity = json.dumps(
        {
            "organization": organization_id,
            "configuration": config.model_dump(mode="json"),
            "models": user_config.model_dump(mode="json"),
            "sample_rate": audio_config.transport_out_sample_rate,
            "version": 1,
        },
        sort_keys=True,
        default=str,
    )
    key = hashlib.sha256(identity.encode()).hexdigest()
    async with preparation_slot(key):
        cached = _libraries.get(key)
        if cached and time.monotonic() - cached[0] < 3600:
            _libraries.move_to_end(key)
            return cached[1]
        clips = []
        for entry in config.languages:
            phrases = entry.phrases
            if not phrases:
                prompt = (
                    f"Create exactly 3 very short neutral listening acknowledgments in {entry.language}. "
                    "They mean only 'I am listening, continue'. No agreement, affirmation of facts, "
                    "questions, instructions, promises or emotional assessments. Each must take less "
                    'than one second to speak. Return ONLY JSON: {"phrases": ["..."]}.'
                )
                try:
                    async with asyncio.timeout(15):
                        response = await llm.run_inference(
                            LLMContext([{"role": "user", "content": prompt}]),
                            system_instruction="Generate a small JSON phrase inventory. Do not act as the conversational agent.",
                            max_tokens=200,
                        )
                    parsed = json.loads(response)
                    phrases = BackchannelLanguage(
                        language=entry.language, phrases=parsed["phrases"]
                    ).phrases
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - Other languages can still prepare.
                    logger.warning(
                        "Backchannel phrase generation skipped: {}", type(exc).__name__
                    )
                    continue
            for phrase in dict.fromkeys(phrases):
                try:
                    tts = create_tts_service(
                        synthesis_config(user_config, entry.language),
                        audio_config,
                        correlation_id=correlation_id,
                        organization_id=organization_id,
                    )
                    wav = await synthesize_speech(
                        tts,
                        phrase,
                        sample_rate=audio_config.transport_out_sample_rate,
                        timeout=12,
                        max_duration=3,
                    )
                    clips.append(
                        ListeningClip(
                            entry.language,
                            phrase,
                            decode_clip(wav, audio_config.transport_out_sample_rate),
                        )
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - A bad clip must not stop a call.
                    logger.warning(
                        "Backchannel clip preparation skipped: {}", type(exc).__name__
                    )
        if clips:
            _libraries[key] = (time.monotonic(), clips)
            _libraries.move_to_end(key)
            while len(_libraries) > 16:
                _libraries.popitem(last=False)
        return clips
