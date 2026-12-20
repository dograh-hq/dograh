"""Shared destination and secret handling for telephony configurations."""

from api.services.telephony.registry import ProviderSpec
from api.utils.url_security import Destination, hosted, resolve_destination


def credential_field(value: dict, dotted_path: str):
    current = value
    for part in dotted_path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def changed_endpoint_secrets(
    spec: ProviderSpec | None, request_dict: dict, existing: dict
) -> set[str]:
    """Identify secrets a masked update cannot transfer to a new endpoint."""
    return {
        secret
        for endpoint, secrets in (
            spec.endpoint_credentials if hosted() and spec else ()
        )
        if credential_field(request_dict, endpoint)
        != credential_field(existing, endpoint)
        for secret in secrets
    }


async def validate_telephony_destinations(
    spec: ProviderSpec | None, credentials: dict
) -> None:
    """Check every configured URL declared by the provider on save or restart."""
    if not hosted() or spec is None:
        return
    for endpoint, _ in spec.endpoint_credentials:
        value = credential_field(credentials, endpoint)
        if value is not None:
            await resolve_destination(value, Destination.HTTP, endpoint)
