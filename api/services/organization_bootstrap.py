"""Once-per-organization provisioning of Dograh-managed services.

Bootstrapping does two independent kinds of work:

* **Model services** — mint a hosted organization's MPS service key and store
  it as the organization's default model configuration. Self-hosted
  organizations get no key here: they get one by connecting a Dograh account
  (``dograh_account_connect``).
* **Managed telephony** — one configuration per provider that declares
  ``ProviderSpec.managed_provisioning`` (Cloudonix everywhere, Plivo on hosted
  deployments that enable it), backed by an MPS-owned tenant account.

Each unit is guarded two ways: the organization's own state decides whether
work is needed at all, and a database lease of its own decides which single
caller performs it. Keying on state rather than on a create-time flag is what
makes a failed attempt retryable; the lease is what keeps the retry from racing
itself. Separate leases keep a failing provider from holding back the others,
and give a newly enabled provider a lease no organization has completed yet,
which is how existing organizations get it on their next request.
"""

from datetime import timedelta

from loguru import logger

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.db.organization_configuration_client import LEASE_COMPLETED
from api.enums import OrganizationConfigurationKey
from api.errors.mps import MPSUnavailableError
from api.services.configuration.model_connections import (
    dograh_model_configuration_spec,
)
from api.services.mps_billing import ensure_hosted_mps_billing_account_v2
from api.services.mps_service_key_client import mps_service_key_client

MANAGED_SERVICE_KEY_NAME = "Default Dograh Model Service Key"
MANAGED_CONNECTION_NAME = "Dograh"
DEFAULT_CONFIGURATION_NAME = "Organization default"

# A holder that dies mid-provisioning leaves its lease pending. This bounds how
# long the organization waits before another request is allowed to take over.
# It also paces retries of a provider that keeps failing: its lease is left
# pending rather than released, so it is retried at most this often.
BOOTSTRAP_LEASE_STALE_AFTER = timedelta(minutes=5)

_BOOTSTRAP_KEY = OrganizationConfigurationKey.ORGANIZATION_BOOTSTRAP.value
_CATALOG_DEFAULT_KEY = (
    OrganizationConfigurationKey.MODEL_CONFIGURATION_DEFAULT_UUID.value
)
_MANAGED_TELEPHONY_KEY = OrganizationConfigurationKey.MANAGED_TELEPHONY_BOOTSTRAP.value


def managed_telephony_key(provider: str) -> str:
    """The lease key for one managed telephony provider."""
    return f"{_MANAGED_TELEPHONY_KEY}:{provider}"


def _completed(state: dict, key: str) -> bool:
    return (state.get(key) or {}).get("status") == LEASE_COMPLETED


def _managed_provider_specs():
    # Imported lazily: importing the telephony package registers every
    # provider, which auth routes importing this module should not pay for
    # (or cycle through) at import time.
    from api.services.telephony.managed_configurations import (
        managed_provider_specs,
    )

    return managed_provider_specs()


async def ensure_organization_bootstrapped(
    organization_id: int,
    *,
    created_by: str,
) -> bool:
    """Ensure an organization has its Dograh-managed model services and telephony.

    Cheap enough to call on every authenticated request: an organization that
    has completed bootstrap costs a single indexed read covering every lease.
    Returns True when the organization is fully provisioned.

    Each unit is claimed against its own state, never against a create-time
    flag, so this both completes a half-finished bootstrap and backfills
    organizations that predate a unit — an existing org with a model
    configuration but no managed Plivo gets Plivo on its owner's next sign-in.

    Never raises. A provisioning failure must not fail authentication — the
    caller is a legitimately authenticated user either way.
    """
    try:
        specs = _managed_provider_specs()
        state = await db_client.get_configuration_values(
            organization_id,
            [
                _BOOTSTRAP_KEY,
                _CATALOG_DEFAULT_KEY,
                *(managed_telephony_key(spec.name) for spec in specs),
            ],
        )
    except Exception:
        logger.opt(exception=True).warning(
            "Failed to read bootstrap state for organization {}; will retry",
            organization_id,
        )
        return False

    model_services_done = _completed(state, _BOOTSTRAP_KEY)
    pending_specs = [
        spec
        for spec in specs
        if not _completed(state, managed_telephony_key(spec.name))
    ]
    if model_services_done and not pending_specs:
        return True

    complete = True
    if not model_services_done:
        complete &= await _bootstrap_model_services(
            organization_id, created_by=created_by, state=state
        )
    for spec in pending_specs:
        complete &= await _bootstrap_managed_telephony(
            organization_id, spec, created_by=created_by
        )
    return complete


async def _bootstrap_model_services(
    organization_id: int,
    *,
    created_by: str,
    state: dict,
) -> bool:
    """Mint the service key and default model configuration, once."""
    default = state.get(_CATALOG_DEFAULT_KEY)
    # Self-hosted organizations configure models themselves, so bootstrap
    # never waits on (or mints a key for) their model configuration.
    has_model_configuration = (
        isinstance(default, str) and bool(default)
    ) or DEPLOYMENT_MODE == "oss"

    try:
        owner_token = await db_client.claim_configuration_lease(
            organization_id, _BOOTSTRAP_KEY, BOOTSTRAP_LEASE_STALE_AFTER
        )
    except Exception:
        logger.opt(exception=True).warning(
            "Failed to claim the model-services lease for organization {}",
            organization_id,
        )
        return False
    if owner_token is None:
        # Another request holds the lease and is provisioning right now.
        return False

    try:
        if not has_model_configuration:
            await _provision_model_services(organization_id, created_by=created_by)
    except Exception:
        # Nothing was persisted (or the write itself failed), so let the very
        # next request retry instead of waiting out the staleness window.
        await db_client.release_configuration_lease(
            organization_id, _BOOTSTRAP_KEY, owner_token
        )
        logger.opt(exception=True).warning(
            "Failed to bootstrap model services for organization {}; will retry "
            "on a later request",
            organization_id,
        )
        return False

    # Also reached by organizations configured before the lease existed, so
    # subsequent requests take the single-read fast path.
    await db_client.complete_configuration_lease(
        organization_id, _BOOTSTRAP_KEY, owner_token
    )
    return True


async def _provision_model_services(organization_id: int, *, created_by: str) -> None:
    # Billing is best effort: it is recoverable out of band, and failing the
    # whole bootstrap over it would also cost the org its model config.
    try:
        await ensure_hosted_mps_billing_account_v2(
            organization_id,
            created_by=created_by,
        )
    except Exception:
        logger.opt(exception=True).warning(
            "Failed to initialize hosted MPS billing account for organization {}",
            organization_id,
        )

    service_key = await mint_managed_service_key(organization_id, created_by=created_by)
    # Persist straight away: the service key is already issued and minting is
    # not idempotent, so the shorter the window in which a crash can lose it,
    # the fewer orphaned keys a retry leaves behind.
    await db_client.bootstrap_default_model_configuration(
        organization_id,
        connection_name=MANAGED_CONNECTION_NAME,
        provider="dograh",
        credentials={"api_key": service_key},
        configuration_name=DEFAULT_CONFIGURATION_NAME,
        configuration_for=dograh_model_configuration_spec,
    )


async def _bootstrap_managed_telephony(
    organization_id: int,
    spec,
    *,
    created_by: str,
) -> bool:
    """Provision one provider's managed configuration, once.

    Best effort by design, returning whether it succeeded: a telephony provider
    outage must not fail authentication or discard the organization's other
    independently provisioned services.
    """
    from api.services.telephony.managed_configurations import (
        ensure_managed_configuration,
    )

    key = managed_telephony_key(spec.name)
    try:
        owner_token = await db_client.claim_configuration_lease(
            organization_id, key, BOOTSTRAP_LEASE_STALE_AFTER
        )
    except Exception:
        logger.opt(exception=True).warning(
            "Failed to claim the managed {} lease for organization {}",
            spec.name,
            organization_id,
        )
        return False
    if owner_token is None:
        return False

    try:
        # A claimed lease may belong to a pre-existing row. Refresh its
        # tenant credentials without touching customer-owned configurations.
        await ensure_managed_configuration(organization_id, spec, created_by=created_by)
        await db_client.complete_configuration_lease(organization_id, key, owner_token)
    except Exception:
        # Deliberately leave the lease pending rather than releasing it: the
        # staleness window then throttles retries instead of re-attempting a
        # failing provider on every single request.
        logger.opt(exception=True).error(
            "Failed to provision managed {} telephony for organization {}",
            spec.name,
            organization_id,
        )
        return False

    return True


async def mint_managed_service_key(organization_id: int, *, created_by: str) -> str:
    """Mint an organization's MPS service key.

    Has no side effects beyond the key mint — the caller stores the key, and
    managed telephony is provisioned separately.
    """
    data = await mps_service_key_client.create_service_key(
        name=MANAGED_SERVICE_KEY_NAME,
        description=f"Auto-generated key for organization {organization_id}",
        organization_id=organization_id,
        created_by=created_by,
        expires_in_days=90,
    )
    service_key = data.get("service_key")
    if not service_key:
        raise MPSUnavailableError("create_service_key")
    return service_key
