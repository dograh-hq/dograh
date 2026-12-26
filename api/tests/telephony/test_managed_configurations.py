"""The one path every managed telephony provider is provisioned through.

A provider declares ``ProviderSpec.managed_provisioning``; MPS hands back
tenant credentials; this path stores exactly one configuration per
organization and provider, stamped ``managed_by`` and never the org default.
"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api import constants
from api.db.telephony_configuration_client import TelephonyConfigurationConflictError
from api.services.telephony import managed_configurations as managed
from api.services.telephony import registry
from api.services.telephony.providers.plivo import provisioning as plivo_provisioning
from api.services.telephony.registry import MANAGED_BY, ManagedProvisioning

FETCHED = {"auth_id": "SA123", "auth_token": "sub-token", "provisioning_id": "p-1"}


def _spec(fetch=None, preprocess=None, name="plivo"):
    """A real provider spec with its MPS call and save hook swapped out."""
    return replace(
        registry.get(name),
        managed_provisioning=ManagedProvisioning(
            configuration_name="Dograh Test",
            fetch_credentials=fetch or AsyncMock(return_value=dict(FETCHED)),
        ),
        preprocess_credentials_on_save=preprocess
        or AsyncMock(side_effect=lambda creds, _existing: {**creds, "app": "a-1"}),
    )


def _row(credentials, *, name="Dograh Test", provider="plivo", id=9):
    return SimpleNamespace(id=id, name=name, provider=provider, credentials=credentials)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(managed, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        managed.db_client,
        "list_organization_members",
        AsyncMock(return_value=[SimpleNamespace(role="owner", provider_id="user-1")]),
    )
    calls = SimpleNamespace(
        rows=[],
        create=AsyncMock(side_effect=lambda **kw: _row(kw["credentials"])),
        update=AsyncMock(side_effect=lambda **kw: _row(kw["credentials"])),
    )
    monkeypatch.setattr(
        managed.db_client,
        "list_telephony_configurations",
        AsyncMock(side_effect=lambda _org: list(calls.rows)),
    )
    monkeypatch.setattr(
        managed.db_client, "create_telephony_configuration", calls.create
    )
    monkeypatch.setattr(
        managed.db_client, "update_telephony_configuration", calls.update
    )
    monkeypatch.setattr(
        managed.db_client, "list_phone_numbers_for_config", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(managed, "assert_no_inbound_routing_conflict", AsyncMock())
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "owner"), [("oss", None), ("saas", 42)])
async def test_creates_one_configuration_owned_by_the_right_scope(
    monkeypatch, db, mode, owner
):
    """OSS allocations are owned by the person; hosted ones by the org."""
    monkeypatch.setattr(managed, "DEPLOYMENT_MODE", mode)
    spec = _spec()

    await managed.ensure_managed_configuration(
        42, spec, created_by="member" if mode == "oss" else "user-1"
    )
    expected = {**FETCHED, "managed_by": MANAGED_BY}
    if mode == "oss":
        expected["managed_owner_id"] = "user-1"

    spec.managed_provisioning.fetch_credentials.assert_awaited_once_with(
        owner, "user-1"
    )
    spec.preprocess_credentials_on_save.assert_awaited_once_with(expected, None)
    db.create.assert_awaited_once_with(
        organization_id=42,
        name="Dograh Test",
        provider="plivo",
        credentials={**expected, "app": "a-1"},
        # Never the org default: it cannot dial until the customer adds a
        # number or a carrier.
        is_default_outbound=False,
    )


@pytest.mark.asyncio
async def test_an_unchanged_configuration_is_left_alone(db):
    stored = {**FETCHED, "managed_by": MANAGED_BY, "app": "a-1"}
    db.rows = [_row(stored)]
    spec = _spec(preprocess=AsyncMock(side_effect=lambda creds, _existing: creds))

    result = await managed.ensure_managed_configuration(42, spec, created_by="u")

    assert result is db.rows[0]
    db.create.assert_not_awaited()
    db.update.assert_not_awaited()
    # The save hook sees the stored credentials, so it reuses what it made.
    assert spec.preprocess_credentials_on_save.await_args.args[1] == stored


@pytest.mark.asyncio
async def test_rotated_credentials_update_the_row_through_the_routing_guard(db):
    db.rows = [_row({**FETCHED, "auth_token": "old", "managed_by": MANAGED_BY})]
    spec = _spec(preprocess=AsyncMock(side_effect=lambda creds, _existing: creds))

    await managed.ensure_managed_configuration(42, spec, created_by="u")

    managed.assert_no_inbound_routing_conflict.assert_awaited_once()
    assert db.update.await_args.kwargs["credentials"]["auth_token"] == "sub-token"
    db.create.assert_not_awaited()


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (_row({"managed_by": MANAGED_BY}), True),
        (_row({"managed_by": MANAGED_BY}, name="Sales calls"), True),
        # A customer's own account on the same provider is not ours.
        (_row({"auth_id": "MA-customer"}, name="My Plivo"), False),
        # Same name, but not provisioned by us.
        (_row({}), False),
        # Ours, but for a different provider.
        (_row({"managed_by": MANAGED_BY}, provider="cloudonix"), False),
    ],
)
def test_only_dograhs_own_row_counts_as_managed(row, expected):
    assert (managed.find_managed_configuration([row], _spec()) is not None) is expected


@pytest.mark.parametrize(
    ("mode", "flag", "plivo_managed"),
    [("saas", True, True), ("saas", False, False), ("oss", True, False)],
)
def test_plivo_is_managed_only_on_hosted_deployments_that_enable_it(
    monkeypatch, mode, flag, plivo_managed
):
    monkeypatch.setattr(constants, "DEPLOYMENT_MODE", mode)
    monkeypatch.setattr(constants, "MANAGED_PLIVO_ENABLED", flag)

    names = [spec.name for spec in managed.managed_provider_specs()]

    assert "cloudonix" in names
    assert ("plivo" in names) is plivo_managed


@pytest.mark.asyncio
async def test_mps_subaccount_becomes_plivo_credentials(monkeypatch):
    ensure = AsyncMock(
        return_value={**FETCHED, "status": "ready"},
    )
    monkeypatch.setattr(
        plivo_provisioning.mps_service_key_client, "ensure_plivo_subaccount", ensure
    )

    credentials = await plivo_provisioning.fetch_managed_plivo_credentials(42, "u")

    assert credentials == FETCHED
    ensure.assert_awaited_once_with(organization_id=42, created_by="u")


def test_a_customer_edit_cannot_unmark_the_managed_plivo_row():
    spec = registry.get("plivo")

    assert {"managed_by", "provisioning_id"} <= set(
        spec.server_managed_credential_fields
    )
    assert spec.managed_provisioning.configuration_name == "Dograh Plivo"


@pytest.mark.parametrize("managed_winner", [True, False])
async def test_concurrent_signup_only_reuses_a_managed_row(db, managed_winner):
    winner = _row({"managed_by": MANAGED_BY} if managed_winner else {})

    async def conflict(**kwargs):
        db.rows.append(winner)
        raise TelephonyConfigurationConflictError("configuration name already taken")

    db.create.side_effect = conflict
    if managed_winner:
        assert (
            await managed.ensure_managed_configuration(42, _spec(), created_by="u")
            is winner
        )
    else:
        with pytest.raises(TelephonyConfigurationConflictError):
            await managed.ensure_managed_configuration(42, _spec(), created_by="u")
    db.update.assert_not_awaited()


async def test_oss_refresh_cannot_switch_to_another_members_domain(monkeypatch, db):
    monkeypatch.setattr(managed, "DEPLOYMENT_MODE", "oss")
    db.rows = [
        _row(
            {"managed_by": MANAGED_BY, "provisioning_id": "original"},
            provider="cloudonix",
        )
    ]
    spec = _spec(name="cloudonix")
    assert (
        await managed.ensure_managed_configuration(
            42, spec, created_by="another-member"
        )
        is db.rows[0]
    )
    spec.managed_provisioning.fetch_credentials.assert_not_awaited()
    spec.preprocess_credentials_on_save.assert_not_awaited()
    db.update.assert_not_awaited()


async def test_oss_refresh_uses_stored_owner_and_preserves_mismatched_allocation(
    monkeypatch, db
):
    monkeypatch.setattr(managed, "DEPLOYMENT_MODE", "oss")
    db.rows = [
        _row(
            {
                "managed_by": MANAGED_BY,
                "managed_owner_id": "original-owner",
                "provisioning_id": "original",
            },
            provider="cloudonix",
        )
    ]
    spec = _spec(name="cloudonix")
    assert (
        await managed.ensure_managed_configuration(42, spec, created_by="other")
        is db.rows[0]
    )
    spec.managed_provisioning.fetch_credentials.assert_awaited_once_with(
        None, "original-owner"
    )
    db.update.assert_not_awaited()
