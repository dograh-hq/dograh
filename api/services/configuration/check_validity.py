import time
from typing import Optional, TypedDict

import httpx
import openai
from deepgram import DeepgramClient
from groq import Groq
from starlette.concurrency import run_in_threadpool

# try:
#     from pyneuphonic import Neuphonic
# except ImportError:
#     Neuphonic = None
from api.schemas.ai_model_configuration import (
    EffectiveAIModelConfiguration,
)
from api.services.configuration.model_destinations import (
    model_http_options,
    validate_provider_origin,
    validate_service_destinations,
)
from api.services.configuration.registry import (
    HOPPER_API_BASE_URL,
    ServiceConfig,
    ServiceProviders,
)
from api.services.mps_service_key_client import mps_service_key_client
from api.utils.url_security import validate_user_configured_service_url

AuthContext = TypedDict(
    "AuthContext",
    {"organization_id": Optional[int], "created_by": Optional[str]},
    total=False,
)


class APIKeyStatus(TypedDict):
    model: str
    message: str


class APIKeyStatusResponse(TypedDict):
    status: list[APIKeyStatus]


_OPENAI_COMPATIBLE_PROVIDER_NAMES = {
    ServiceProviders.ATLASCLOUD.value: "Atlas Cloud",
    ServiceProviders.HOPPER.value: "Hopper",
}

_OPENAI_COMPATIBLE_PROVIDER_BASE_URLS = {
    ServiceProviders.HOPPER.value: HOPPER_API_BASE_URL,
}


class UserConfigurationValidator:
    def __init__(self):
        self._dograh_service_key_validation_cache: dict[str, bool] = {}
        self._gnani_key_cache: dict[str, bool] = {}
        self._validator_map = {
            ServiceProviders.OPENAI.value: self._check_openai_api_key,
            ServiceProviders.ATLASCLOUD.value: self._check_openai_api_key,
            ServiceProviders.HOPPER.value: self._check_openai_api_key,
            ServiceProviders.DEEPGRAM.value: self._check_deepgram_api_key,
            ServiceProviders.GROQ.value: self._check_groq_api_key,
            ServiceProviders.OPENROUTER.value: self._check_openrouter_api_key,
            ServiceProviders.INWORLD.value: self._check_inworld_api_key,
            ServiceProviders.ELEVENLABS.value: self._validate_elevenlabs_api_key,
            ServiceProviders.GOOGLE.value: self._check_google_api_key,
            ServiceProviders.AZURE.value: self._check_azure_api_key,
            ServiceProviders.AZURE_SPEECH.value: self._check_azure_speech_api_key,
            ServiceProviders.CARTESIA.value: self._check_cartesia_api_key,
            ServiceProviders.DOGRAH.value: self._check_dograh_api_key,
            ServiceProviders.SARVAM.value: self._check_sarvam_api_key,
            ServiceProviders.SPEECHMATICS.value: self._check_speechmatics_api_key,
            ServiceProviders.CAMB.value: self._check_camb_api_key,
            ServiceProviders.AWS_BEDROCK.value: self._check_aws_bedrock_api_key,
            ServiceProviders.SPEACHES.value: self._check_speaches_api_key,
            ServiceProviders.HUGGINGFACE.value: self._check_huggingface_api_key,
            ServiceProviders.GOOGLE_VERTEX.value: self._check_google_vertex_llm_api_key,
            ServiceProviders.OPENAI_REALTIME.value: self._check_openai_api_key,
            ServiceProviders.GROK_REALTIME.value: self._check_grok_realtime_api_key,
            ServiceProviders.ULTRAVOX_REALTIME.value: self._check_ultravox_realtime_api_key,
            ServiceProviders.GOOGLE_REALTIME.value: self._check_google_api_key,
            ServiceProviders.GOOGLE_VERTEX_REALTIME.value: self._check_google_vertex_realtime_api_key,
            ServiceProviders.AZURE_REALTIME.value: self._check_azure_realtime_api_key,
            ServiceProviders.AWS_NOVA_SONIC.value: self._check_aws_bedrock_api_key,
            ServiceProviders.ASSEMBLYAI.value: self._check_assemblyai_api_key,
            ServiceProviders.GLADIA.value: self._check_gladia_api_key,
            ServiceProviders.SONIOX.value: self._check_soniox_api_key,
            ServiceProviders.RIME.value: self._check_rime_api_key,
            ServiceProviders.MINIMAX.value: self._check_minimax_api_key,
            ServiceProviders.SMALLEST.value: self._check_smallest_api_key,
            ServiceProviders.XAI.value: self._check_xai_api_key,
            ServiceProviders.LMNT.value: self._check_lmnt_api_key,
            ServiceProviders.MURF.value: self._check_murf_api_key,
            ServiceProviders.SPEECHIFY.value: self._check_speechify_api_key,
            ServiceProviders.GNANI.value: self._check_gnani_api_key,
        }

    async def validate(
        self,
        configuration: EffectiveAIModelConfiguration,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> APIKeyStatusResponse:
        return await run_in_threadpool(
            self._validate, configuration, organization_id, created_by
        )

    def _validate(
        self, configuration, organization_id, created_by
    ) -> APIKeyStatusResponse:
        # A managed configuration commonly repeats one service key across LLM,
        # STT, TTS, and embeddings. Validate that credential once per request.
        self._dograh_service_key_validation_cache.clear()
        self._gnani_key_cache.clear()
        self._auth_context: AuthContext = {
            "organization_id": organization_id,
            "created_by": created_by,
        }
        status_list = []

        status_list.extend(self._validate_service(configuration.llm, "llm"))
        if configuration.llm_fallback is not None:
            for index, rule in enumerate(configuration.llm_fallback.rules):
                status_list.extend(
                    self._validate_service(rule.target, f"llm_fallback_{index + 1}")
                )
        if configuration.is_realtime:
            status_list.extend(
                self._validate_service(
                    configuration.realtime, "realtime", required=True
                )
            )
        else:
            status_list.extend(self._validate_service(configuration.stt, "stt"))
            status_list.extend(self._validate_service(configuration.tts, "tts"))
        # Embeddings is optional - only validate if configured
        status_list.extend(
            self._validate_service(
                configuration.embeddings, "embeddings", required=False
            )
        )

        if status_list:
            raise ValueError(status_list)

        return {"status": [{"model": "all", "message": "ok"}]}

    def validate_connection(
        self,
        service_config: ServiceConfig,
        organization_id: int | None = None,
        created_by: str | None = None,
    ) -> None:
        """Validate a saved connection, checking every key in its pool.

        The existing provider checks are synchronous; callers must run this
        method in a worker thread rather than block an async request handler.
        """
        self._dograh_service_key_validation_cache.clear()
        self._gnani_key_cache.clear()
        self._auth_context = {
            "organization_id": organization_id,
            "created_by": created_by,
        }
        keys = service_config.get_all_api_keys()
        selections = (
            [service_config.model_copy(update={"api_key": key}) for key in keys]
            if keys
            else [service_config]
        )
        errors = []
        for index, selection in enumerate(selections):
            errors.extend(
                f"Key {index + 1}: {error['message']}"
                for error in self._validate_service(selection, "connection")
            )
        if errors:
            raise ValueError("; ".join(errors))

    def _validate_service(
        self,
        service_config: Optional[ServiceConfig],
        service_name: str,
        required: bool = True,
    ) -> list[APIKeyStatus]:
        """Validate a service configuration and return any error statuses."""
        if not service_config:
            if required:
                return [{"model": service_name, "message": "API key is missing"}]
            return []  # Optional service not configured is OK

        provider = service_config.provider

        try:
            validate_service_destinations(service_config)
        except ValueError as exc:
            return [{"model": service_name, "message": str(exc)}]
        for url_field in ("base_url", "endpoint"):
            url = getattr(service_config, url_field, None)
            if url:
                try:
                    validate_user_configured_service_url(
                        url,
                        field_name=url_field,
                    )
                    role = (
                        "llm"
                        if service_name.startswith("llm_fallback_")
                        else service_name
                    )
                    validate_provider_origin(url, provider, role=role)
                except ValueError as e:
                    return [{"model": service_name, "message": str(e)}]

        # Speaches doesn't require an API key
        if provider == ServiceProviders.SPEACHES.value:
            try:
                if not self._check_speaches_api_key(provider, service_config):
                    return [
                        {
                            "model": service_name,
                            "message": f"Invalid {provider} configuration",
                        }
                    ]
            except ValueError as e:
                return [{"model": service_name, "message": str(e)}]
            return []

        # Vertex Realtime uses service-account credentials (or ADC) instead of api_key
        if provider == ServiceProviders.GOOGLE_VERTEX_REALTIME.value:
            try:
                if not self._check_google_vertex_realtime_api_key(
                    provider, service_config
                ):
                    return [
                        {
                            "model": service_name,
                            "message": f"Invalid {provider} configuration",
                        }
                    ]
            except ValueError as e:
                return [{"model": service_name, "message": str(e)}]
            return []

        # Vertex LLM uses service-account credentials (or ADC) instead of api_key
        if provider == ServiceProviders.GOOGLE_VERTEX.value:
            try:
                if not self._check_google_vertex_llm_api_key(provider, service_config):
                    return [
                        {
                            "model": service_name,
                            "message": f"Invalid {provider} configuration",
                        }
                    ]
            except ValueError as e:
                return [{"model": service_name, "message": str(e)}]
            return []

        # AWS Bedrock services use IAM credentials instead of api_key.
        if provider in {
            ServiceProviders.AWS_BEDROCK.value,
            ServiceProviders.AWS_NOVA_SONIC.value,
        }:
            try:
                if not self._check_aws_bedrock_api_key(provider, service_config):
                    return [
                        {
                            "model": service_name,
                            "message": f"Invalid {provider} credentials",
                        }
                    ]
            except ValueError as e:
                return [{"model": service_name, "message": str(e)}]
            return []

        # MiniMax TTS requires a group_id alongside the API key.
        # LLM configs don't expose group_id, so only check when the field exists.
        if provider == ServiceProviders.MINIMAX.value and hasattr(
            service_config, "group_id"
        ):
            if not getattr(service_config, "group_id", None):
                return [
                    {
                        "model": service_name,
                        "message": "group_id is required for MiniMax TTS",
                    }
                ]

        api_key = service_config.api_key

        try:
            if not self._check_api_key(provider, api_key, service_config):
                return [
                    {
                        "model": service_name,
                        "message": (
                            f"Invalid {provider} API key. Please verify your API key is "
                            f"correct, has not expired, and has the required permissions."
                        ),
                    }
                ]
        except ValueError as e:
            return [{"model": service_name, "message": str(e)}]

        return []

    def _check_api_key(
        self,
        provider: str,
        api_key: str,
        service_config: Optional[ServiceConfig] = None,
    ) -> bool:
        """Check if an API key for a provider is valid."""
        validator = self._validator_map.get(provider)
        if not validator:
            return False

        if provider in (
            ServiceProviders.OPENAI.value,
            ServiceProviders.ATLASCLOUD.value,
            ServiceProviders.HOPPER.value,
            ServiceProviders.OPENAI_REALTIME.value,
        ):
            return validator(provider, api_key, service_config)
        return validator(provider, api_key)

    def _check_openai_api_key(
        self, model: str, api_key: str, service_config: Optional[ServiceConfig] = None
    ) -> bool:
        provider_name = _OPENAI_COMPATIBLE_PROVIDER_NAMES.get(model, "OpenAI")
        client_kwargs = {"api_key": api_key}
        base_url = (
            getattr(service_config, "base_url", None) if service_config else None
        ) or _OPENAI_COMPATIBLE_PROVIDER_BASE_URLS.get(model)
        if base_url:
            client_kwargs["base_url"] = base_url
        options = model_http_options(base_url, probe=True)
        client = openai.OpenAI(**client_kwargs, **options)
        try:
            client.models.list()
            return True
        except openai.AuthenticationError:
            if base_url and "openai.com" not in base_url:
                raise ValueError(
                    f"Invalid {provider_name} API key. The key was rejected by the API at "
                    "the configured endpoint. "
                    "Please check that your API key is correct and has not been revoked."
                )
            raise ValueError(
                "Invalid OpenAI API key. The key was rejected by the OpenAI API. "
                "Please check that your API key is correct and has not been revoked. "
                "You can verify your keys at https://platform.openai.com/api-keys."
            )
        except openai.APIConnectionError:
            if base_url:
                raise ValueError(
                    "Could not connect to the OpenAI-compatible API at the configured endpoint. "
                    "Please verify that the base_url is correct and reachable, and try again."
                )
            raise ValueError(
                "Could not connect to the OpenAI API. Please check your network connection "
                "and try again."
            )
        except openai.APIError:
            if base_url:
                raise ValueError(
                    "The OpenAI-compatible API at the configured endpoint returned an error while "
                    "validating the API key. Please verify that the base_url is correct, "
                    "the service is available, and the API key is valid."
                )
            raise ValueError(
                "The OpenAI API returned an error while validating the API key. "
                "Please try again later."
            )
        except Exception:
            if base_url:
                raise ValueError(
                    f"Failed to validate the {provider_name} API key using the API at "
                    "the configured endpoint. "
                    "Please verify that the base_url is correct and reachable, and that the "
                    "API key is valid."
                )
            raise ValueError(
                f"Failed to validate the {provider_name} API key. Please try again later."
            )

        finally:
            if options:
                options["http_client"].close()

    def _check_deepgram_api_key(self, model: str, api_key: str) -> bool:
        try:
            deepgram = DeepgramClient(api_key=api_key)
            deepgram.manage.v1.projects.list()
            return True
        except Exception:
            raise ValueError(
                "Invalid Deepgram API key. The key was rejected by the Deepgram API. "
                "Please check that your API key is correct and active. "
                "You can verify your keys at https://console.deepgram.com/."
            )

    def _check_groq_api_key(self, model: str, api_key: str) -> bool:
        client = Groq(api_key=api_key)
        try:
            client.models.list()
            return True
        except Exception:
            raise ValueError(
                "Invalid Groq API key. The key was rejected by the Groq API. "
                "Please check that your API key is correct and active. "
                "You can verify your keys at https://console.groq.com/keys."
            )

    def _validate_elevenlabs_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_google_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_azure_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_azure_speech_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_azure_realtime_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_cartesia_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_dograh_api_key(self, model: str, api_key: str) -> bool:
        if api_key.startswith("dgr"):
            raise ValueError(
                "You provided a Dograh API key (dgr...) instead of a service key. "
                "Please use a service key (mps...)."
            )
        auth = getattr(self, "_auth_context", {})
        if api_key in self._dograh_service_key_validation_cache:
            return self._dograh_service_key_validation_cache[api_key]

        is_valid = mps_service_key_client.validate_service_key(
            api_key,
            organization_id=auth.get("organization_id"),
            created_by=auth.get("created_by"),
        )
        self._dograh_service_key_validation_cache[api_key] = is_valid
        return is_valid

    def _check_sarvam_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_openrouter_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_inworld_api_key(self, model: str, api_key: str) -> bool:
        try:
            response = httpx.get(
                "https://api.inworld.ai/voices/v1/voices",
                headers={"Authorization": f"Basic {api_key}"},
                params={"pageSize": 1},
                timeout=10.0,
            )
            response.raise_for_status()
            return True
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                raise ValueError(
                    "Invalid Inworld API key. The key was rejected by the Inworld API. "
                    "Please verify that your API key is correct, active, and has voice read access."
                ) from exc
            raise ValueError(
                "The Inworld API returned an error while validating the API key. "
                "Please try again later."
            ) from exc
        except httpx.RequestError as exc:
            raise ValueError(
                "Could not connect to the Inworld API. Please check your network connection "
                "and try again."
            ) from exc

    def _check_grok_realtime_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_xai_api_key(self, model: str, api_key: str) -> bool:
        # Use the TTS voices endpoint as a best-effort smoke test. Some xAI keys
        # can be scoped in ways that block listing voices even though the key is
        # still intended for TTS usage, so only a clear auth failure rejects save.
        try:
            response = httpx.get(
                "https://api.x.ai/v1/tts/voices",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10.0,
            )
        except httpx.RequestError:
            raise ValueError(
                "Could not connect to the xAI API. Please check your network "
                "connection and try again."
            )
        if response.status_code == 200:
            return True
        if response.status_code == 401:
            raise ValueError(
                "Invalid xAI API key. The key was rejected by the xAI API. "
                "Please check that your API key is correct and active. "
                "You can verify your keys at "
                "https://console.x.ai."
            )
        return True

    def _check_lmnt_api_key(self, model: str, api_key: str) -> bool:
        raise ValueError(
            "LMNT is no longer available. Please select another TTS provider."
        )

    def _check_speechify_api_key(self, model: str, api_key: str) -> bool:
        # Best-effort smoke test against Speechify's voice-list endpoint. Only a
        # clear auth failure rejects the save; connection failures and other
        # statuses are treated as inconclusive so transient errors or API
        # changes don't block valid keys.
        try:
            response = httpx.get(
                "https://api.speechify.ai/v1/voices?limit=1",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10.0,
            )
        except httpx.RequestError:
            return True
        if response.status_code == 401:
            raise ValueError(
                "Invalid Speechify API key. The key was rejected by the Speechify API. "
                "Please check that your API key is correct and active. "
                "You can find your key at https://platform.speechify.ai."
            )
        if response.status_code == 403:
            raise ValueError(
                "Speechify API authorization failed: the key was recognized but is "
                "not allowed to access the TTS API (expired plan, revoked key, or "
                "missing scope). Check your key and plan at "
                "https://platform.speechify.ai."
            )
        return True

    def _check_murf_api_key(self, model: str, api_key: str) -> bool:
        # Best-effort smoke test against Murf's voice list. Only a clear auth
        # failure rejects the save; other statuses stay inconclusive.
        try:
            response = httpx.get(
                "https://api.murf.ai/v1/speech/voices",
                headers={"api-key": api_key},
                timeout=10.0,
            )
        except httpx.RequestError:
            raise ValueError(
                "Could not connect to the Murf API. Please check your network "
                "connection and try again."
            )
        if response.status_code in (401, 403):
            raise ValueError(
                "Invalid Murf API key. The key was rejected by the Murf API. "
                "Please check that your API key is correct and active. "
                "You can find your key at https://murf.ai/api/docs."
            )
        return True

    def _check_ultravox_realtime_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_speechmatics_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_camb_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_speaches_api_key(self, model: str, service_config) -> bool:
        if not getattr(service_config, "base_url", None):
            raise ValueError("base_url is required for Speaches services")
        return True

    def _check_huggingface_api_key(self, model: str, api_key: str) -> bool:
        if not api_key.startswith("hf_"):
            raise ValueError(
                "Invalid Hugging Face API token format. Use a token that starts with "
                "'hf_' and has Inference Providers permission."
            )
        return True

    def _check_google_vertex_realtime_api_key(self, model: str, service_config) -> bool:
        if not getattr(service_config, "project_id", None):
            raise ValueError("project_id is required for Google Vertex Realtime")
        if not getattr(service_config, "location", None):
            raise ValueError("location is required for Google Vertex Realtime")
        return True

    def _check_google_vertex_llm_api_key(self, model: str, service_config) -> bool:
        if not getattr(service_config, "project_id", None):
            raise ValueError("project_id is required for Google Vertex")
        if not getattr(service_config, "location", None):
            raise ValueError("location is required for Google Vertex")
        return True

    def _check_aws_bedrock_api_key(self, model: str, service_config) -> bool:
        if not service_config.aws_access_key or not service_config.aws_secret_key:
            raise ValueError("AWS access key and secret key are required for Bedrock")
        return True

    def _check_assemblyai_api_key(self, model: str, service_config) -> bool:
        return True

    def _check_gladia_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_soniox_api_key(self, model: str, api_key: str) -> bool:
        try:
            response = httpx.get(
                "https://api.soniox.com/v1/models",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10.0,
            )
            response.raise_for_status()
            return True
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                raise ValueError(
                    "Invalid Soniox API key. The key was rejected by the Soniox API. "
                    "Please verify that your API key is correct and active."
                ) from exc
            raise ValueError(
                "The Soniox API returned an error while validating the API key. "
                "Please try again later."
            ) from exc
        except httpx.RequestError as exc:
            raise ValueError(
                "Could not connect to the Soniox API. Please check your network "
                "connection and try again."
            ) from exc

    def _check_gnani_api_key(self, model: str, api_key: str) -> bool:
        # LLM, STT and TTS on one agent share this key. Gnani allows one
        # request per second, so a second check in the same save would be
        # rejected even though the key is valid.
        cached = self._gnani_key_cache.get(api_key)
        if cached is not None:
            return cached
        response = None
        for attempt in range(2):
            try:
                response = httpx.get(
                    "https://api.vachana.ai/stt/v3/batch/jobs",
                    params={"limit": 1},
                    headers={"X-API-Key-ID": api_key},
                    timeout=10.0,
                )
            except httpx.RequestError as exc:
                raise ValueError(
                    "Could not connect to the Gnani API. Please check your network "
                    "connection and try again."
                ) from exc
            if response.status_code != 429 or attempt == 1:
                break
            time.sleep(1.1)
        if response.status_code == 401:
            raise ValueError(
                "Invalid Gnani API key. The key was rejected by the Gnani API. "
                "Please verify that your API key is correct and active."
            )
        # 403 means the key is valid but lacks the speech-to-text scope, which
        # is expected for a key issued only for text-to-speech or the LLM.
        if response.status_code in (200, 403):
            self._gnani_key_cache[api_key] = True
            return True
        raise ValueError(
            "The Gnani API returned an error while validating the API key. "
            "Please try again later."
        )

    def _check_rime_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_minimax_api_key(self, model: str, api_key: str) -> bool:
        return True

    def _check_smallest_api_key(self, model: str, api_key: str) -> bool:
        return True
