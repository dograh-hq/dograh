"""Plivo telephony provider package."""

import uuid
from typing import Any, Dict

import aiohttp
from fastapi import HTTPException
from loguru import logger

from api.errors.failure import redact_failure_message
from api.services.telephony.registry import (
    ManagedProvisioning,
    ProviderSpec,
    ProviderUIField,
    ProviderUIMetadata,
    register,
)
from api.utils.common import get_backend_endpoints

from .config import PlivoConfigurationRequest
from .provider import PlivoProvider
from .provisioning import (
    MANAGED_CONFIGURATION_NAME,
    fetch_managed_plivo_credentials,
    managed_plivo_enabled,
    plivo_number_purchase_params,
)
from .transport import create_transport

PLIVO_API_BASE_URL = "https://api.plivo.com/v1"
# Plivo's list endpoints cap a page at 20 objects.
_PLIVO_PAGE_SIZE = 20


async def _find_application(
    session: aiohttp.ClientSession,
    auth: aiohttp.BasicAuth,
    auth_id: str,
    app_name: str,
) -> str | None:
    """Return None only after a complete, successful search of the account."""
    endpoint = f"{PLIVO_API_BASE_URL}/Account/{auth_id}/Application/"
    offset = 0

    def lookup_failure(reason: str) -> HTTPException:
        # Plivo may have accepted an earlier POST before a local save failed.
        # Never create a second Application on an inconclusive lookup.
        logger.warning(
            "[Plivo] Application lookup failed at offset {} ({})", offset, reason
        )
        return HTTPException(
            status_code=502,
            detail="Could not check for an existing Plivo Application. Please retry.",
        )

    while True:
        try:
            async with session.get(
                endpoint,
                params={"limit": _PLIVO_PAGE_SIZE, "offset": offset},
                auth=auth,
            ) as response:
                if response.status != 200:
                    raise lookup_failure(f"HTTP {response.status}")
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise lookup_failure(type(exc).__name__) from exc

        objects = data.get("objects") if isinstance(data, dict) else None
        if not isinstance(objects, list):
            raise lookup_failure("invalid list")
        for app in objects:
            if not isinstance(app, dict) or not isinstance(app.get("app_name"), str):
                raise lookup_failure("invalid Application")
            if app["app_name"] == app_name:
                app_id = app.get("app_id")
                if type(app_id) is int and app_id > 0:
                    return str(app_id)
                if not isinstance(app_id, str) or not app_id.strip():
                    raise lookup_failure("missing Application ID")
                return app_id

        meta = data.get("meta")
        if not isinstance(meta, dict) or "next" not in meta:
            raise lookup_failure("missing pagination")
        if meta["next"] is None:
            return None
        if not objects or not isinstance(meta["next"], str) or not meta["next"]:
            raise lookup_failure("invalid pagination")
        offset += len(objects)


def _config_loader(value: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "provider": "plivo",
        "auth_id": value.get("auth_id"),
        "managed_by": value.get("managed_by"),
        "auth_token": value.get("auth_token"),
        "application_id": value.get("application_id"),
        "from_numbers": value.get("from_numbers", []),
    }


async def _ensure_application_id(
    credentials: Dict[str, Any],
    existing_credentials: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Auto-create a Plivo Application if one wasn't supplied.

    The application is created with our inbound dispatcher URL pre-set — the
    same URL ``configure_inbound`` would POST later — so inbound calls work
    immediately for any number bound to this application.
    """
    if credentials.get("application_id"):
        return credentials

    auth_id = credentials.get("auth_id")
    auth_token = credentials.get("auth_token")
    if not auth_id or not auth_token:
        return credentials

    backend_endpoint, _ = await get_backend_endpoints()
    inbound_url = f"{backend_endpoint}/api/v1/telephony/inbound/run"

    # A managed subaccount's Application is named after its provisioning id,
    # so a retry after a failed save (the row is written after this runs)
    # reuses it instead of piling up Applications on the subaccount.
    provisioning_id = credentials.get("provisioning_id")
    app_name = (
        f"dograh-{provisioning_id}"
        if provisioning_id
        else f"dograh-{uuid.uuid4().hex[:12]}"
    )
    endpoint = f"{PLIVO_API_BASE_URL}/Account/{auth_id}/Application/"
    body = {
        "app_name": app_name,
        "answer_url": inbound_url,
        "answer_method": "POST",
        "hangup_url": "",
    }
    auth = aiohttp.BasicAuth(auth_id, auth_token)

    try:
        async with aiohttp.ClientSession() as session:
            if provisioning_id:
                existing_id = await _find_application(session, auth, auth_id, app_name)
                if existing_id:
                    logger.info("[Plivo] reusing the managed inbound Application")
                    return {**credentials, "application_id": existing_id}
            async with session.post(endpoint, json=body, auth=auth) as response:
                if response.status not in (200, 201, 202):
                    # Keep the provider's diagnostic and support request ID,
                    # never the entire response or our Basic credentials.
                    try:
                        error = await response.json(content_type=None)
                    except (ValueError, aiohttp.ClientError):
                        error = None
                    diagnostic = {}
                    if isinstance(error, dict):
                        for field in ("api_id", "error", "message", "error_code"):
                            value = error.get(field)
                            if not isinstance(value, (str, int)):
                                continue
                            text = str(value)
                            for secret in (auth.encode(), auth_id, auth_token):
                                text = text.replace(secret, "[redacted]")
                            diagnostic[field] = " ".join(
                                redact_failure_message(text).split()
                            )[:500]
                    logger.error(
                        "[Plivo] applicationCreate failed (HTTP {}): {}",
                        response.status,
                        diagnostic,
                    )
                    raise HTTPException(
                        status_code=response.status,
                        detail=(
                            f"Failed to auto-create Plivo Application: "
                            f"HTTP {response.status}"
                        ),
                    )
                data = await response.json()
    except aiohttp.ClientError as e:
        logger.error("[Plivo] applicationCreate transport error ({})", type(e).__name__)
        raise HTTPException(
            status_code=502,
            detail="Failed to reach Plivo to auto-create application",
        ) from e

    created_id = data.get("app_id")
    if not created_id:
        logger.error("[Plivo] applicationCreate response missing app_id")
        raise HTTPException(
            status_code=502,
            detail="Plivo applicationCreate response missing app_id",
        )

    logger.info("[Plivo] auto-created inbound Application")
    return {**credentials, "application_id": str(created_id)}


_UI_METADATA = ProviderUIMetadata(
    display_name="Plivo",
    docs_url="https://docs.dograh.com/integrations/telephony/plivo",
    fields=[
        ProviderUIField(name="auth_id", label="Auth ID", type="text", sensitive=True),
        ProviderUIField(
            name="auth_token", label="Auth Token", type="password", sensitive=True
        ),
        ProviderUIField(
            name="application_id",
            label="Application ID",
            type="text",
            required=False,
            description=(
                "Plivo Application ID whose answer_url is updated when inbound "
                "workflows are attached to numbers on this account. Leave blank "
                "and we will auto-create one for you on save."
            ),
        ),
        ProviderUIField(
            name="from_numbers",
            label="Phone Numbers",
            type="string-array",
            description="E.164-formatted Plivo phone numbers used for outbound calls",
        ),
    ],
)


SPEC = ProviderSpec(
    name="plivo",
    provider_cls=PlivoProvider,
    config_loader=_config_loader,
    transport_factory=create_transport,
    transport_sample_rate=8000,
    config_request_cls=PlivoConfigurationRequest,
    ui_metadata=_UI_METADATA,
    account_id_credential_field="auth_id",
    inbound_account_verifier=PlivoProvider.verify_inbound_account,
    preprocess_credentials_on_save=_ensure_application_id,
    # Hosted organizations get a subaccount of Dograh's Plivo account. These
    # mark the row as ours; a customer's edit must not drop them.
    server_managed_credential_fields=(
        "managed_by",
        "managed_owner_id",
        "provisioning_id",
    ),
    managed_provisioning=ManagedProvisioning(
        configuration_name=MANAGED_CONFIGURATION_NAME,
        fetch_credentials=fetch_managed_plivo_credentials,
        is_enabled=managed_plivo_enabled,
        number_purchase_params=plivo_number_purchase_params,
    ),
)


register(SPEC)


__all__ = [
    "SPEC",
    "PlivoConfigurationRequest",
    "PlivoProvider",
    "create_transport",
]
