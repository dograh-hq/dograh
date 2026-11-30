from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.db.organization_configuration_client import LEASE_COMPLETED, LEASE_PENDING
from api.schemas.model_connections import ModelConfigurationSpec
from api.services import organization_bootstrap as bootstrap
from api.services.telephony import managed_configurations

ORG_ID = 42
CREATED_BY = "provider-user"
EXISTING_DEFAULT = "existing-configuration-uuid"
MINTED_KEY = "minted-svc-key"
LEASE_OWNER_TOKEN = "lease-owner-token"


@pytest.fixture(autouse=True)
def hosted_deployment(monkeypatch):
    monkeypatch.setattr(bootstrap, "DEPLOYMENT_MODE", "saas")


@pytest.fixture(autouse=True)
def specs(monkeypatch):
    """Managed telephony providers enabled in this deployment.

    Autouse so no test depends on which providers the real registry enables.
    """
    specs = [SimpleNamespace(name="cloudonix")]
    monkeypatch.setattr(bootstrap, "_managed_provider_specs", lambda: specs)
    return specs


@pytest.fixture(autouse=True)
def state(monkeypatch):
    """Model-services lease, catalog default and per-provider leases.

    All absent by default. Autouse so no test hits the DB.
    """
    state = SimpleNamespace(sentinel=None, default=None, telephony={})

    async def read(_organization_id, keys):
        values = {
            bootstrap._BOOTSTRAP_KEY: state.sentinel,
            bootstrap._CATALOG_DEFAULT_KEY: state.default,
            **{
                bootstrap.managed_telephony_key(provider): value
                for provider, value in state.telephony.items()
            },
        }
        return {key: values[key] for key in keys if values.get(key) is not None}

    monkeypatch.setattr(
        bootstrap.db_client, "get_configuration_values", AsyncMock(side_effect=read)
    )
    return state


@pytest.fixture(autouse=True)
def sip_present(monkeypatch):
    """Whether the managed configuration already exists; False by default."""
    mock = AsyncMock(return_value=False)
    monkeypatch.setattr(managed_configurations, "has_managed_configuration", mock)
    return mock


@pytest.fixture(autouse=True)
def sip(monkeypatch):
    """Managed telephony provisioning. Autouse so no test reaches a provider."""
    mock = AsyncMock()
    monkeypatch.setattr(managed_configurations, "ensure_managed_configuration", mock)
    return mock


@pytest.fixture
def lease(monkeypatch):
    """Every claim wins unless its key is listed in ``calls.held``."""
    held: set[str] = set()

    async def claim(_organization_id, key, _stale_after):
        return None if key in held else LEASE_OWNER_TOKEN

    calls = SimpleNamespace(
        held=held,
        claim=AsyncMock(side_effect=claim),
        complete=AsyncMock(),
        release=AsyncMock(),
    )
    monkeypatch.setattr(bootstrap.db_client, "claim_configuration_lease", calls.claim)
    monkeypatch.setattr(
        bootstrap.db_client, "complete_configuration_lease", calls.complete
    )
    monkeypatch.setattr(
        bootstrap.db_client, "release_configuration_lease", calls.release
    )
    return calls


@pytest.fixture
def mps(monkeypatch):
    create_service_key = AsyncMock(return_value={"service_key": MINTED_KEY})
    monkeypatch.setattr(
        bootstrap.mps_service_key_client, "create_service_key", create_service_key
    )
    monkeypatch.setattr(bootstrap, "ensure_hosted_mps_billing_account_v2", AsyncMock())
    return create_service_key


@pytest.fixture
def catalog(monkeypatch):
    """The atomic connection + default configuration write."""
    mock = AsyncMock(return_value="new-configuration-uuid")
    monkeypatch.setattr(
        bootstrap.db_client, "bootstrap_default_model_configuration", mock
    )
    return mock


DONE = {"status": LEASE_COMPLETED}
CLOUDONIX_KEY = bootstrap.managed_telephony_key("cloudonix")
PLIVO_KEY = bootstrap.managed_telephony_key("plivo")


def _claimed_keys(lease):
    return [call.args[1] for call in lease.claim.await_args_list]


def _completed_keys(lease):
    return [call.args[1] for call in lease.complete.await_args_list]


@pytest.mark.asyncio
async def test_completed_bootstrap_short_circuits(state, lease, mps, catalog, sip):
    state.sentinel = DONE
    state.telephony["cloudonix"] = DONE

    assert await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    lease.claim.assert_not_awaited()
    mps.assert_not_awaited()
    sip.assert_not_awaited()
    # One read covers the model-services lease and every provider's lease.
    bootstrap.db_client.get_configuration_values.assert_awaited_once()
    keys = bootstrap.db_client.get_configuration_values.await_args.args[1]
    assert CLOUDONIX_KEY in keys


@pytest.mark.asyncio
async def test_pending_sentinel_does_not_short_circuit(
    state, lease, mps, catalog, sip, sip_present
):
    """Only a terminal lease means done; a pending one is work in progress."""
    state.sentinel = {"status": LEASE_PENDING}
    state.default = EXISTING_DEFAULT
    state.telephony["cloudonix"] = DONE

    await bootstrap.ensure_organization_bootstrapped(ORG_ID, created_by=CREATED_BY)

    assert _claimed_keys(lease) == [bootstrap._BOOTSTRAP_KEY]


@pytest.mark.asyncio
async def test_fully_provisioned_org_backfills_its_leases(
    state, lease, mps, catalog, sip, sip_present
):
    """Orgs provisioned before the leases existed must reach the fast path
    without minting a key or reprovisioning telephony."""
    state.default = EXISTING_DEFAULT
    sip_present.return_value = True

    assert await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    mps.assert_not_awaited()
    catalog.assert_not_awaited()
    sip.assert_not_awaited()
    assert _completed_keys(lease) == [bootstrap._BOOTSTRAP_KEY, CLOUDONIX_KEY]


@pytest.mark.asyncio
async def test_existing_org_gets_owner_scoped_sip_without_minting_a_second_key(
    state, lease, mps, catalog, sip, specs
):
    """The backfill case: a default configuration exists, SIP does not.

    Re-minting would strand the org's current key and issue a second billable
    one. Telephony is independent and uses the bootstrap owner's identity.
    """
    state.default = EXISTING_DEFAULT

    assert await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    mps.assert_not_awaited()
    catalog.assert_not_awaited()
    sip.assert_awaited_once_with(ORG_ID, specs[0], created_by=CREATED_BY)
    assert _completed_keys(lease) == [bootstrap._BOOTSTRAP_KEY, CLOUDONIX_KEY]


@pytest.mark.asyncio
async def test_new_org_mints_key_and_independently_provisions_sip(
    state, lease, mps, catalog, sip, specs
):
    assert await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    mps.assert_awaited_once()
    catalog.assert_awaited_once()
    assert catalog.await_args.args == (ORG_ID,)
    kwargs = catalog.await_args.kwargs
    assert kwargs["provider"] == "dograh"
    assert kwargs["credentials"] == {"api_key": MINTED_KEY}
    connection_uuid = str(uuid4())
    spec = ModelConfigurationSpec.model_validate(
        kwargs["configuration_for"](connection_uuid)
    )
    assert spec.mode == "pipeline"
    assert {
        str(getattr(spec, role).provider_connection_uuid)
        for role in ("llm", "stt", "tts", "embeddings")
    } == {connection_uuid}
    sip.assert_awaited_once_with(ORG_ID, specs[0], created_by=CREATED_BY)
    assert _completed_keys(lease) == [bootstrap._BOOTSTRAP_KEY, CLOUDONIX_KEY]


@pytest.mark.asyncio
async def test_every_enabled_provider_is_provisioned_through_one_path(
    state, lease, mps, catalog, sip, specs
):
    specs.append(SimpleNamespace(name="plivo"))

    assert await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    assert [call.args[1].name for call in sip.await_args_list] == [
        "cloudonix",
        "plivo",
    ]
    assert _completed_keys(lease) == [
        bootstrap._BOOTSTRAP_KEY,
        CLOUDONIX_KEY,
        PLIVO_KEY,
    ]


@pytest.mark.asyncio
async def test_a_newly_enabled_provider_reaches_already_bootstrapped_orgs(
    state, lease, mps, catalog, sip, specs
):
    """Turning a provider on gives it a lease nobody has completed, so every
    existing org picks it up on its next request — and only it."""
    state.sentinel = DONE
    state.default = EXISTING_DEFAULT
    state.telephony["cloudonix"] = DONE
    specs.append(SimpleNamespace(name="plivo"))

    assert await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    assert _claimed_keys(lease) == [PLIVO_KEY]
    sip.assert_awaited_once_with(ORG_ID, specs[1], created_by=CREATED_BY)
    mps.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_failing_provider_does_not_hold_back_the_others(
    state, lease, mps, catalog, sip, specs
):
    state.sentinel = DONE
    specs.append(SimpleNamespace(name="plivo"))

    async def ensure(_organization_id, spec, *, created_by):
        if spec.name == "cloudonix":
            raise RuntimeError("Cloudonix unavailable")

    sip.side_effect = ensure

    assert not await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    assert _completed_keys(lease) == [PLIVO_KEY]
    # Left pending, not released: the staleness window paces the retry.
    lease.release.assert_not_awaited()


@pytest.mark.asyncio
async def test_losing_the_lease_skips_provisioning(state, lease, mps, catalog, sip):
    """A concurrent request already holds both; doing the work again would
    duplicate keys and remote accounts."""
    lease.held.update({bootstrap._BOOTSTRAP_KEY, CLOUDONIX_KEY})

    assert not await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    mps.assert_not_awaited()
    catalog.assert_not_awaited()
    sip.assert_not_awaited()
    lease.complete.assert_not_awaited()
    lease.release.assert_not_awaited()


@pytest.mark.asyncio
async def test_key_mint_failure_releases_the_lease(state, lease, mps, catalog, sip):
    """Nothing was persisted, so the next request should retry immediately."""
    mps.side_effect = RuntimeError("MPS down")

    assert not await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    catalog.assert_not_awaited()
    lease.release.assert_awaited_once_with(
        ORG_ID, bootstrap._BOOTSTRAP_KEY, LEASE_OWNER_TOKEN
    )
    # Telephony does not depend on the key and still goes ahead.
    assert _completed_keys(lease) == [CLOUDONIX_KEY]


@pytest.mark.asyncio
async def test_missing_service_key_is_treated_as_failure(state, lease, mps, catalog):
    """A 200 with no key must not mark the org bootstrapped and never retry."""
    mps.return_value = {}

    assert not await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    catalog.assert_not_awaited()
    lease.release.assert_awaited_once_with(
        ORG_ID, bootstrap._BOOTSTRAP_KEY, LEASE_OWNER_TOKEN
    )
    assert bootstrap._BOOTSTRAP_KEY not in _completed_keys(lease)


@pytest.mark.asyncio
async def test_sip_failure_leaves_the_lease_pending_for_a_throttled_retry(
    state, lease, mps, catalog, sip
):
    """Releasing would retry a failing provider on every request; the
    staleness window should pace it instead."""
    state.default = EXISTING_DEFAULT
    sip.side_effect = RuntimeError("Cloudonix unavailable")

    assert not await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    assert CLOUDONIX_KEY not in _completed_keys(lease)
    lease.release.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_org_keeps_its_configuration_when_sip_fails(
    state, lease, mps, catalog, sip
):
    sip.side_effect = RuntimeError("Cloudonix unavailable")

    assert not await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    catalog.assert_awaited_once()
    assert _completed_keys(lease) == [bootstrap._BOOTSTRAP_KEY]
    lease.release.assert_not_awaited()


@pytest.mark.asyncio
async def test_billing_failure_does_not_discard_the_model_configuration(
    monkeypatch, state, lease, mps, catalog, sip
):
    monkeypatch.setattr(
        bootstrap,
        "ensure_hosted_mps_billing_account_v2",
        AsyncMock(side_effect=RuntimeError("billing down")),
    )

    assert await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    catalog.assert_awaited_once()
    assert bootstrap._BOOTSTRAP_KEY in _completed_keys(lease)


@pytest.mark.asyncio
async def test_unreadable_state_never_fails_authentication(
    monkeypatch, state, lease, mps, catalog, sip
):
    monkeypatch.setattr(
        bootstrap.db_client,
        "get_configuration_values",
        AsyncMock(side_effect=RuntimeError("db down")),
    )

    assert not await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    lease.claim.assert_not_awaited()
    mps.assert_not_awaited()


@pytest.mark.asyncio
async def test_unclaimable_lease_never_fails_authentication(
    state, lease, mps, catalog, sip
):
    lease.claim.side_effect = RuntimeError("db down")

    assert not await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )

    mps.assert_not_awaited()
    sip.assert_not_awaited()


@pytest.mark.asyncio
async def test_oss_signup_provisions_sip_without_minting_a_key(
    monkeypatch, lease, mps, catalog, sip
):
    # Self-hosted installs get a key by connecting a Dograh account instead.
    monkeypatch.setattr(bootstrap, "DEPLOYMENT_MODE", "oss")
    assert await bootstrap.ensure_organization_bootstrapped(
        ORG_ID, created_by=CREATED_BY
    )
    mps.assert_not_awaited()
    catalog.assert_not_awaited()
    sip.assert_awaited_once()
    assert _completed_keys(lease) == [bootstrap._BOOTSTRAP_KEY, CLOUDONIX_KEY]
