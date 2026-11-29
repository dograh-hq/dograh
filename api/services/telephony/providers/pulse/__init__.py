"""Pulse (ConnectHub) telephony provider package."""

import secrets
from typing import Any, Dict

from fastapi import HTTPException

from api.services.telephony.registry import (
    ProviderSpec,
    ProviderUIField,
    ProviderUIMetadata,
    register,
)

from .client import PulseAPIError, PulseClient
from .config import (
    DEFAULT_AUTH_BASE_URL,
    DEFAULT_CALL_LOG_URL,
    DEFAULT_CLICK_TO_CALL_URL,
    PulseConfigurationRequest,
    PulseConfigurationResponse,
)
from .provider import PulseProvider
from .serializers import PULSE_SAMPLE_RATE
from .transport import create_transport

INBOUND_WS_TOKEN_FIELD = "inbound_ws_token"


def _config_loader(value: Dict[str, Any]) -> Dict[str, Any]:
    # Do not load from_numbers from credentials — factory attaches active
    # phone numbers from telephony_phone_numbers after this runs.
    return {
        "provider": "pulse",
        "accountcode": value.get("accountcode"),
        "membername": value.get("membername"),
        "memberpassword": value.get("memberpassword"),
        "api_base_url": value.get("api_base_url"),
        "click_to_call_url": value.get("click_to_call_url"),
        "call_log_url": value.get("call_log_url"),
        INBOUND_WS_TOKEN_FIELD: value.get(INBOUND_WS_TOKEN_FIELD),
    }


async def _preprocess_credentials_on_save(
    credentials: Dict[str, Any],
    existing_credentials: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Verify the Pulse login and mint the inbound socket token.

    The token is the only thing authenticating Pulse's inbound websocket (it
    signs nothing), so it is server-generated, never accepted from clients,
    and carried forward across updates so mapped numbers keep working.
    """
    credentials = dict(credentials)
    client = PulseClient(
        accountcode=credentials.get("accountcode") or "",
        membername=credentials.get("membername") or "",
        memberpassword=credentials.get("memberpassword") or "",
        api_base_url=credentials.get("api_base_url"),
    )
    try:
        await client.get_token(refresh=True)
    except PulseAPIError as e:
        status = 400 if e.status_code in (400, 401, 403) else 502
        raise HTTPException(status_code=status, detail=str(e)) from e

    if not credentials.get(INBOUND_WS_TOKEN_FIELD):
        credentials[INBOUND_WS_TOKEN_FIELD] = secrets.token_urlsafe(32)
    return credentials


_UI_METADATA = ProviderUIMetadata(
    display_name="Pulse",
    docs_url="https://docs.dograh.com/integrations/telephony/custom",
    fields=[
        ProviderUIField(
            name="accountcode",
            label="Account Code",
            type="text",
            sensitive=True,
            description="Pulse ConnectHub account code",
        ),
        ProviderUIField(
            name="membername",
            label="Member Name",
            type="text",
            sensitive=True,
        ),
        ProviderUIField(
            name="memberpassword",
            label="Member Password",
            type="password",
            sensitive=True,
        ),
        ProviderUIField(
            name="api_base_url",
            label="ConnectHub API URL",
            type="text",
            required=False,
            placeholder=DEFAULT_AUTH_BASE_URL,
            description="Leave blank to use the default ConnectHub endpoint.",
        ),
        ProviderUIField(
            name="click_to_call_url",
            label="Click-to-Call URL",
            type="text",
            required=False,
            placeholder=DEFAULT_CLICK_TO_CALL_URL,
            description="Leave blank to use the default click-to-call endpoint.",
        ),
        ProviderUIField(
            name="call_log_url",
            label="Call Log URL",
            type="text",
            required=False,
            placeholder=DEFAULT_CALL_LOG_URL,
            description="Leave blank to use the default call log endpoint.",
        ),
    ],
)


SPEC = ProviderSpec(
    name="pulse",
    provider_cls=PulseProvider,
    config_loader=_config_loader,
    transport_factory=create_transport,
    transport_sample_rate=PULSE_SAMPLE_RATE,
    config_request_cls=PulseConfigurationRequest,
    ui_metadata=_UI_METADATA,
    account_id_credential_field="accountcode",
    server_managed_credential_fields=(INBOUND_WS_TOKEN_FIELD,),
    preprocess_credentials_on_save=_preprocess_credentials_on_save,
)

register(SPEC)

__all__ = [
    "SPEC",
    "PulseConfigurationRequest",
    "PulseConfigurationResponse",
    "PulseProvider",
    "create_transport",
]
