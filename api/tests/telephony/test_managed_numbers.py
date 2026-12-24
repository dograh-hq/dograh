"""Renting numbers on a Dograh-managed configuration.

MPS buys, bills and releases the number; Dograh keeps it as an ordinary phone
number on the managed configuration, tagged with its rental so that removing
it gives the number back instead of leaving it billing.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from api import constants
from api.db.models import OrganizationModel
from api.errors.mps import MPSRequestRejectedError, MPSUnavailableError
from api.routes import organization as routes
from api.schemas.telephony_config import TelephonyConfigurationUpdateRequest
from api.schemas.telephony_phone_number import (
    PhoneNumberCreateRequest,
    PhoneNumberPurchaseRequest,
    ProviderSyncStatus,
)
from api.services.telephony import managed_numbers
from api.services.telephony.registry import MANAGED_BY

NUMBER = "+14155550100"
KEY = "purchase-key-0001"
APPLICATION_ID = "16880528452919577"
RENTAL = {
    "rental_id": "rental-1",
    "number": NUMBER,
    "country_iso": "US",
    "number_type": "local",
    "status": "active",
    "monthly_price_credits": "50.0000",
    "current_period_start": "2026-11-28T00:00:00Z",
    "current_period_end": "2026-12-28T00:00:00Z",
    "created_at": "2026-11-28T00:00:00Z",
}
MANAGED = {
    "auth_id": "SATEST",
    "auth_token": "sub-token",
    "application_id": APPLICATION_ID,
    "managed_by": MANAGED_BY,
    "provisioning_id": "prov-1",
}


@pytest.fixture(autouse=True)
def plivo_rentals_enabled(monkeypatch):
    monkeypatch.setattr(constants, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(constants, "MANAGED_PLIVO_ENABLED", True)


@pytest.fixture
def mps(monkeypatch):
    client = managed_numbers.mps_service_key_client
    fake = SimpleNamespace(
        search=AsyncMock(
            return_value=[
                {
                    "number": NUMBER,
                    "country_iso": "US",
                    "number_type": "local",
                    "region": "California",
                    "city": "San Francisco",
                    "rate_center": None,
                    "monthly_price_credits": "50.0000",
                }
            ]
        ),
        buy=AsyncMock(return_value=dict(RENTAL)),
        release=AsyncMock(return_value={**RENTAL, "status": "released"}),
    )
    monkeypatch.setattr(client, "search_managed_numbers", fake.search)
    monkeypatch.setattr(client, "buy_managed_number", fake.buy)
    monkeypatch.setattr(client, "release_managed_number", fake.release)
    return fake


@pytest.fixture
async def org(async_session, db_session, monkeypatch):
    monkeypatch.setattr(managed_numbers, "NUMBER_RENTALS_ENABLED", True)
    monkeypatch.setattr(routes, "db_client", db_session)
    monkeypatch.setattr(managed_numbers, "db_client", db_session)
    # Provider-side inbound wiring is covered elsewhere and talks to Plivo.
    monkeypatch.setattr(
        routes,
        "_sync_inbound_for_phone_number",
        AsyncMock(return_value=ProviderSyncStatus(ok=True)),
    )
    organization = OrganizationModel(provider_id=f"managed-numbers-{uuid4()}")
    async_session.add(organization)
    await async_session.flush()
    config = await db_session.create_telephony_configuration(
        organization_id=organization.id,
        name="Dograh Plivo",
        provider="plivo",
        credentials=dict(MANAGED),
    )
    return SimpleNamespace(
        id=organization.id,
        config=config,
        user=SimpleNamespace(
            selected_organization_id=organization.id, provider_id="stack-user-1"
        ),
        db=db_session,
    )


async def _buy(org, key=KEY):
    return await routes.purchase_phone_number(
        org.config.id,
        PhoneNumberPurchaseRequest(number=NUMBER, idempotency_key=key, label="Sales"),
        org.user,
    )


@pytest.mark.parametrize(
    ("provider", "credentials", "flag", "can_buy"),
    [
        ("plivo", MANAGED, True, True),
        # The provider is switched off for this deployment.
        ("plivo", MANAGED, False, False),
        # The customer's own Plivo account: Dograh does not sell into it.
        ("plivo", {"auth_id": "MA-customer", "auth_token": "t"}, True, False),
        # Managed, but this provider has no numbers to rent.
        ("cloudonix", {"managed_by": MANAGED_BY}, True, False),
    ],
)
def test_only_managed_configurations_of_a_renting_provider_can_buy(
    monkeypatch, provider, credentials, flag, can_buy
):
    monkeypatch.setattr(constants, "MANAGED_PLIVO_ENABLED", flag)
    configuration = SimpleNamespace(
        provider=provider, credentials=credentials, inactive=False
    )

    assert (managed_numbers.number_purchase_spec(configuration) is not None) is can_buy


@pytest.mark.parametrize("application_id", [APPLICATION_ID, None])
async def test_new_rentals_are_paused(mps, monkeypatch, application_id):
    config = SimpleNamespace(
        id=1,
        credentials={**MANAGED, "application_id": application_id},
        provider="plivo",
        inactive=False,
    )
    reserve = AsyncMock(return_value=None)
    monkeypatch.setattr(managed_numbers.db_client, "reserve_number_purchase", reserve)
    with pytest.raises(managed_numbers.ManagedNumberError) as search:
        await managed_numbers.search_numbers(
            config,
            organization_id=1,
            created_by="user",
            country_iso="US",
            number_type="local",
            pattern=None,
        )
    with pytest.raises(managed_numbers.ManagedNumberError) as buy:
        await managed_numbers.buy_number(
            config,
            organization_id=1,
            created_by="user",
            number=NUMBER,
            idempotency_key=KEY,
        )
    for error in (search, buy):
        assert error.value.status_code == 403
        assert "coming soon" in str(error.value)
    assert reserve.await_args.kwargs["allow_new"] is False
    mps.search.assert_not_awaited()
    mps.buy.assert_not_awaited()


async def test_paused_rentals_allow_matching_pending_retry(mps, monkeypatch):
    config = SimpleNamespace(
        id=1, credentials=MANAGED, provider="plivo", inactive=False
    )
    pending = SimpleNamespace(
        id=2,
        telephony_configuration_id=1,
        extra_metadata={
            "provider": {"rental": {"status": "purchasing", "idempotency_key": KEY}}
        },
    )
    reserve = AsyncMock(return_value=pending)
    saved = SimpleNamespace(id=pending.id)
    apply = AsyncMock(return_value=saved)
    monkeypatch.setattr(managed_numbers.db_client, "reserve_number_purchase", reserve)
    monkeypatch.setattr(managed_numbers.db_client, "apply_rental_snapshot", apply)
    result = await managed_numbers.buy_number(
        config, organization_id=1, created_by="user", number=NUMBER, idempotency_key=KEY
    )
    assert result is saved
    assert reserve.await_args.kwargs["allow_new"] is False
    assert mps.buy.await_args.kwargs["idempotency_key"] == KEY
    apply.assert_awaited_once_with(1, 1, RENTAL, reservation_id=pending.id)


async def test_search_returns_mps_numbers_with_their_price(org, mps):
    result = await routes.search_available_phone_numbers(
        org.config.id,
        country_iso="us",
        number_type="local",
        pattern="415",
        user=org.user,
    )

    assert [n.number for n in result.numbers] == [NUMBER]
    assert result.numbers[0].monthly_price_credits == "50.0000"
    assert mps.search.await_args.kwargs == {
        "organization_id": org.id,
        "created_by": "stack-user-1",
        "country_iso": "US",
        "number_type": "local",
        "pattern": "415",
    }


async def test_buying_rents_through_mps_and_adds_a_tagged_number(org, mps):
    response = await _buy(org)

    mps.buy.assert_awaited_once_with(
        "plivo",
        organization_id=org.id,
        created_by="stack-user-1",
        number=NUMBER,
        idempotency_key=KEY,
        # Bound to the configuration's Application, whose answer URL is
        # Dograh's inbound dispatcher.
        params={"app_id": APPLICATION_ID},
    )
    assert response.address_normalized == NUMBER
    assert response.label == "Sales"
    rental = response.extra_metadata["provider"]["rental"]
    assert rental["rental_id"] == "rental-1"
    assert rental["monthly_price_credits"] == "50.0000"


async def test_retrying_a_purchase_returns_the_same_number(org, mps):
    first = await _buy(org)
    second = await _buy(org)

    assert second.id == first.id
    mps.buy.assert_awaited_once()
    assert len(await org.db.list_phone_numbers_for_config(org.config.id)) == 1


async def test_cannot_pay_again_for_a_released_row_before_removing_it(org, mps):
    await _buy(org)
    await org.db.apply_rental_snapshot(
        org.config.id, org.id, {**RENTAL, "status": "released"}
    )
    with pytest.raises(HTTPException) as error:
        await _buy(org, key="different-purchase")
    assert error.value.status_code == 409
    mps.buy.assert_awaited_once()


async def test_polling_pages_distinct_configurations_with_open_rentals(
    org, async_session
):
    async def add(config, suffix, **rental):
        await org.db.create_phone_number(
            organization_id=config.organization_id,
            telephony_configuration_id=config.id,
            address=f"+141555501{suffix:02d}",
            extra_metadata={"legacy": "\x00", "provider": {"rental": rental}},
        )

    async def matches(after=0):
        configs = await org.db.managed_rental_configurations(after)
        return [c.id for c in configs]

    first = org.config
    await add(first, 1, rental_id="one", status="released")
    await add(first, 2, idempotency_key="two", status="failed")
    assert await matches() == []
    await add(first, 3, idempotency_key="three")
    assert await matches() == [first.id]
    await add(first, 4, rental_id="four", status="active")

    other = OrganizationModel(provider_id=f"managed-numbers-{uuid4()}")
    async_session.add(other)
    await async_session.flush()
    second = await org.db.create_telephony_configuration(
        organization_id=other.id,
        name="Dograh Plivo",
        provider="plivo",
        credentials=dict(MANAGED),
    )
    await add(second, 5, rental_id="five", status="active")
    assert await matches() == [first.id, second.id]
    assert await matches(after=first.id) == [second.id]
    assert await matches(after=second.id) == []


async def test_polling_skips_managed_configurations_without_rentals(org):
    configs = await org.db.managed_rental_configurations()
    assert org.config.id not in [c.id for c in configs]


@pytest.mark.parametrize("field", ["auth_id", "auth_token", "application_id"])
async def test_cannot_replace_managed_account_even_when_sales_are_off(
    org, monkeypatch, field
):
    monkeypatch.setattr(constants, "MANAGED_PLIVO_ENABLED", False)
    request = TelephonyConfigurationUpdateRequest(
        config={"provider": "plivo", **MANAGED, field: "replacement"}
    )
    with pytest.raises(HTTPException) as error:
        await routes.update_telephony_configuration(org.config.id, request, org.user)
    assert error.value.status_code == 409


async def test_a_number_already_in_the_org_is_refused_before_paying(org, mps):
    other = await org.db.create_telephony_configuration(
        organization_id=org.id,
        name="My Twilio",
        provider="twilio",
        credentials={"account_sid": "AC1", "auth_token": "t"},
    )
    await org.db.create_phone_number(
        organization_id=org.id, telephony_configuration_id=other.id, address=NUMBER
    )

    with pytest.raises(HTTPException) as raised:
        await _buy(org)

    assert raised.value.status_code == 409
    mps.buy.assert_not_awaited()


async def test_mps_refusal_reaches_the_customer(org, mps):
    mps.buy.side_effect = MPSRequestRejectedError(
        "buy_managed_number",
        status_code=402,
        code="insufficient_credits",
        message="Add credits to buy this number.",
    )

    with pytest.raises(HTTPException) as raised:
        await _buy(org)

    assert raised.value.status_code == 402
    assert raised.value.detail == "Add credits to buy this number."
    assert await org.db.list_phone_numbers_for_config(org.config.id) == []


async def test_customer_configurations_cannot_buy(org, mps):
    customer = await org.db.create_telephony_configuration(
        organization_id=org.id,
        name="My Plivo",
        provider="plivo",
        credentials={"auth_id": "MA-customer", "auth_token": "t"},
    )

    with pytest.raises(HTTPException) as raised:
        await routes.purchase_phone_number(
            customer.id,
            PhoneNumberPurchaseRequest(number=NUMBER, idempotency_key=KEY),
            org.user,
        )

    assert raised.value.status_code == 400
    mps.buy.assert_not_awaited()


async def test_an_operator_cannot_forge_a_rental(org, monkeypatch):
    monkeypatch.setattr(routes, "_ensure_provider_phone_number", AsyncMock())
    monkeypatch.setattr(routes, "assert_no_inbound_routing_conflict", AsyncMock())

    response = await routes.create_phone_number(
        org.config.id,
        PhoneNumberCreateRequest(
            address=NUMBER,
            extra_metadata={
                "provider": {"rental": {"rental_id": "someone-elses"}},
                "note": "kept",
            },
        ),
        org.user,
    )

    assert response.extra_metadata == {"note": "kept"}


async def test_deleting_a_bought_number_releases_it_first(org, mps):
    bought = await _buy(org)

    result = await routes.delete_phone_number(org.config.id, bought.id, org.user)

    mps.release.assert_awaited_once_with(
        "plivo",
        organization_id=org.id,
        created_by="stack-user-1",
        rental_id="rental-1",
    )
    assert result["message"] == "Phone number released"
    assert await org.db.list_phone_numbers_for_config(org.config.id) == []


async def test_a_refused_release_keeps_the_number(org, mps):
    bought = await _buy(org)
    mps.release.side_effect = MPSRequestRejectedError(
        "release_managed_number",
        status_code=409,
        code="release_in_progress",
        message="This number is already being released.",
    )

    with pytest.raises(HTTPException) as raised:
        await routes.delete_phone_number(org.config.id, bought.id, org.user)

    assert raised.value.status_code == 409
    assert len(await org.db.list_phone_numbers_for_config(org.config.id)) == 1


@pytest.mark.parametrize(
    "response",
    [
        {"rental_id": "another-rental", "status": "released"},
        {"rental_id": RENTAL["rental_id"], "status": "active"},
        {"rental_id": RENTAL["rental_id"], "status": "purchasing"},
        {"rental_id": RENTAL["rental_id"]},
        {},
    ],
)
async def test_unconfirmed_release_preserves_number_and_rental(org, mps, response):
    bought = await _buy(org)
    await org.db.set_default_caller_id(bought.id, org.config.id)
    mps.release.return_value = response

    with pytest.raises(MPSUnavailableError) as exc:
        await routes.delete_phone_number(org.config.id, bought.id, org.user)

    assert exc.value.operation == "release_managed_number"
    routes._sync_inbound_for_phone_number.assert_not_awaited()
    [row] = await org.db.list_phone_numbers_for_config(org.config.id)
    assert row.is_active and row.is_default_caller_id
    assert managed_numbers.rental_of(row) == bought.extra_metadata["provider"]["rental"]


async def test_release_in_progress_disables_routing_but_keeps_the_rental(org, mps):
    bought = await _buy(org)
    await org.db.set_default_caller_id(bought.id, org.config.id)
    mps.release.side_effect = [
        {**RENTAL, "status": "releasing"},
        {**RENTAL, "status": "released"},
    ]
    with pytest.raises(HTTPException) as raised:
        await routes.delete_phone_number(org.config.id, bought.id, org.user)
    assert raised.value.status_code == 409
    routes._sync_inbound_for_phone_number.assert_not_awaited()
    [row] = await org.db.list_phone_numbers_for_config(org.config.id)
    assert not row.is_active and not row.is_default_caller_id
    assert managed_numbers.rental_of(row)["status"] == "releasing"
    await routes.delete_phone_number(org.config.id, bought.id, org.user)
    assert await org.db.list_phone_numbers_for_config(org.config.id) == []


async def test_already_failed_purchase_can_be_removed(org, mps):
    bought = await _buy(org)
    mps.release.return_value = {**RENTAL, "status": "failed"}
    await routes.delete_phone_number(org.config.id, bought.id, org.user)
    assert await org.db.list_phone_numbers_for_config(org.config.id) == []


async def test_a_released_number_stops_routing_even_if_the_detach_fails(
    org, mps, monkeypatch
):
    """Once MPS gave the number back, it must not stay the active default
    caller ID while the provider detach is retried."""
    bought = await _buy(org)
    monkeypatch.setattr(
        routes,
        "_sync_inbound_for_phone_number",
        AsyncMock(return_value=ProviderSyncStatus(ok=False, message="Plivo down")),
    )

    with pytest.raises(HTTPException) as raised:
        await routes.delete_phone_number(org.config.id, bought.id, org.user)

    assert raised.value.status_code == 502
    [row] = await org.db.list_phone_numbers_for_config(org.config.id)
    assert row.is_active is False and row.is_default_caller_id is False


async def test_a_rental_mps_does_not_know_is_still_removed(org, mps):
    bought = await _buy(org)
    mps.release.side_effect = MPSRequestRejectedError(
        "release_managed_number",
        status_code=404,
        code="not_found",
        message="No such number.",
    )

    await routes.delete_phone_number(org.config.id, bought.id, org.user)

    assert await org.db.list_phone_numbers_for_config(org.config.id) == []


async def test_a_configuration_with_bought_numbers_cannot_be_deleted(org, mps):
    bought = await _buy(org)

    with pytest.raises(HTTPException) as raised:
        await routes.delete_telephony_configuration(org.config.id, org.user)
    assert raised.value.status_code == 409

    await routes.delete_phone_number(org.config.id, bought.id, org.user)
    result = await routes.delete_telephony_configuration(org.config.id, org.user)
    assert result["message"] == "Telephony configuration deleted"


async def test_polling_disables_released_number_and_preserves_terminal_state(org, mps):
    first = await _buy(org)
    await org.db.set_default_caller_id(first.id, org.config.id)
    await org.db.apply_rental_snapshot(
        org.config.id, org.id, {**RENTAL, "status": "released"}
    )
    row = await org.db.get_phone_number_for_config(first.id, org.config.id)
    assert not row.is_active and not row.is_default_caller_id
    await org.db.apply_rental_snapshot(org.config.id, org.id, RENTAL)
    row = await org.db.update_phone_number(first.id, org.config.id, is_active=True)
    assert not row.is_active
    assert row.extra_metadata["provider"]["rental"]["status"] == "released"
    await org.db.refresh_phone_number_from_provider(
        first.id, org.config.id, provider_metadata={"number": NUMBER}
    )
    row = await org.db.get_phone_number_for_config(first.id, org.config.id)
    assert row.extra_metadata["provider"]["rental"]["status"] == "released"
    assert await org.db.set_default_caller_id(first.id, org.config.id) is None


async def test_polling_scoped_to_organization_and_managed_configs(org, mps):
    first = await _buy(org)
    configs = await org.db.managed_rental_configurations()
    assert org.config.id in [c.id for c in configs]
    await org.db.apply_rental_snapshot(
        org.config.id, org.id + 999, {**RENTAL, "status": "released"}
    )
    row = await org.db.get_phone_number_for_config(first.id, org.config.id)
    assert row.is_active


async def test_confirmed_purchase_failure_is_machine_readable(org, mps):
    mps.buy.side_effect = MPSRequestRejectedError(
        "buy_managed_number",
        status_code=409,
        code="purchase_failed",
        message="Plivo declined: account verification required. Credits refunded.",
    )
    with pytest.raises(HTTPException) as error:
        await _buy(org)
    assert error.value.detail == {
        "error": "purchase_failed",
        "message": "Plivo declined: account verification required. Credits refunded.",
    }


async def test_sync_follows_mps_pages_and_applies_release_when_sales_are_off(
    org, mps, monkeypatch
):
    from api.tasks import managed_rentals

    first = await _buy(org)
    monkeypatch.setattr(constants, "MANAGED_PLIVO_ENABLED", False)
    monkeypatch.setattr(managed_rentals, "DEPLOYMENT_MODE", "saas")
    pages = AsyncMock(
        side_effect=[
            {"rentals": [{**RENTAL, "rental_id": "older"}], "next_cursor": 12},
            {"rentals": [{**RENTAL, "status": "released"}], "next_cursor": None},
        ]
    )
    monkeypatch.setattr(
        managed_rentals.mps_service_key_client, "managed_rental_page", pages
    )
    await managed_rentals.sync_managed_rentals(
        {"redis": AsyncMock(get=AsyncMock(return_value=None))}
    )
    assert [call.args for call in pages.await_args_list] == [
        ("plivo", org.id, 0),
        ("plivo", org.id, 12),
    ]
    row = await org.db.get_phone_number_for_config(first.id, org.config.id)
    assert not row.is_active
    assert managed_numbers.rental_of(row)["status"] == "released"


@pytest.mark.parametrize(
    "number",
    [
        "alice",
        "sip:alice@example.com",
        "+0123456789",
        "14155550100",
        "+1234567890123456",
    ],
)
def test_purchase_requires_an_e164_number(number):
    with pytest.raises(ValidationError):
        PhoneNumberPurchaseRequest(number=number, idempotency_key=KEY)


async def test_purchase_reserves_number_and_configuration_before_calling_mps(org, mps):
    async def check_reservation(*args, **kwargs):
        [pending] = await org.db.list_phone_numbers_for_config(org.config.id)
        assert not pending.is_active
        assert managed_numbers.rental_of(pending) == {
            "status": "purchasing",
            "idempotency_key": KEY,
        }
        with pytest.raises(HTTPException) as error:
            await routes.delete_telephony_configuration(org.config.id, org.user)
        assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            await routes.delete_phone_number(org.config.id, pending.id, org.user)
        assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            await _buy(org, key="another-attempt")
        assert error.value.status_code == 409
        return RENTAL

    mps.buy.side_effect = check_reservation
    result = await _buy(org)
    assert result.is_active and result.country_code == "US"
    assert "idempotency_key" not in result.extra_metadata["provider"]["rental"]
    mps.buy.assert_awaited_once()
    mps.release.assert_not_awaited()


async def test_stale_configuration_cannot_start_purchase_after_deletion(org, mps):
    await routes.delete_telephony_configuration(org.config.id, org.user)
    with pytest.raises(managed_numbers.ManagedNumberError):
        await managed_numbers.buy_number(
            org.config,
            organization_id=org.id,
            created_by="user",
            number=NUMBER,
            idempotency_key=KEY,
        )
    mps.buy.assert_not_awaited()


async def test_pending_or_unconfirmed_purchase_keeps_retry_identity(org, mps):
    mps.buy.side_effect = [
        MPSUnavailableError("buy_managed_number"),
        MPSRequestRejectedError(
            "buy_managed_number",
            status_code=409,
            code="purchase_in_progress",
            message="Pending",
        ),
        RENTAL,
    ]
    with pytest.raises(MPSUnavailableError):
        await _buy(org)
    [pending] = await org.db.list_phone_numbers_for_config(org.config.id)
    with pytest.raises(HTTPException) as error:
        await _buy(org)
    assert error.value.detail == {"error": "purchase_in_progress", "message": "Pending"}
    result = await _buy(org)
    assert result.id == pending.id and result.is_active
    assert [c.kwargs["idempotency_key"] for c in mps.buy.await_args_list] == [KEY] * 3


async def test_poll_recovers_lost_response_and_ignores_prior_rentals(
    org, mps, monkeypatch
):
    from api.tasks import managed_rentals

    mps.buy.side_effect = MPSUnavailableError("buy_managed_number")
    with pytest.raises(MPSUnavailableError):
        await _buy(org)
    [pending] = await org.db.list_phone_numbers_for_config(org.config.id)
    monkeypatch.setattr(managed_rentals, "DEPLOYMENT_MODE", "saas")
    pages = AsyncMock(
        return_value={
            "rentals": [
                {**RENTAL, "rental_id": "old", "status": "released"},
                {**RENTAL, "rental_id": "other", "number": "+14155550099"},
                RENTAL,
            ]
        }
    )
    monkeypatch.setattr(
        managed_rentals.mps_service_key_client, "managed_rental_page", pages
    )
    await managed_rentals.sync_managed_rentals(
        {"redis": AsyncMock(get=AsyncMock(return_value=None))}
    )
    row = await org.db.get_phone_number_for_config(pending.id, org.config.id)
    assert row.is_active
    assert managed_numbers.rental_of(row)["rental_id"] == RENTAL["rental_id"]
    assert (await _buy(org)).id == pending.id
    mps.buy.assert_awaited_once()


async def test_bound_purchase_retry_and_activation_preserve_manual_disable(org, mps):
    mps.buy.return_value = {**RENTAL, "status": "purchasing"}
    first = await _buy(org)
    assert not first.is_active
    assert (await _buy(org)).id == first.id
    mps.buy.assert_awaited_once()
    active = await org.db.apply_rental_snapshot(org.config.id, org.id, RENTAL)
    assert active.is_active
    await org.db.update_phone_number(first.id, org.config.id, is_active=False)
    renewed = await org.db.apply_rental_snapshot(org.config.id, org.id, RENTAL)
    assert not renewed.is_active


async def test_release_still_calls_mps_after_purchase_capability_removed(
    org, mps, monkeypatch
):
    first = await _buy(org)
    monkeypatch.setattr(managed_numbers, "managed_rental_spec", lambda config: None)
    result = await routes.delete_phone_number(org.config.id, first.id, org.user)
    assert result["message"] == "Phone number released"
    mps.release.assert_awaited_once()


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        ({"rentals": "private-response"}, "Invalid MPS rental list"),
        ({"rentals": [{"rental_id": "private-id"}]}, "Incomplete MPS rental"),
        (
            {"rentals": [{**RENTAL, "number": "private-address"}]},
            "Invalid MPS rental address",
        ),
        ({"rentals": [], "next_cursor": 0}, "Invalid MPS rental cursor"),
        ({"rentals": [], "next_cursor": "private-cursor"}, "Invalid MPS rental cursor"),
    ],
)
async def test_sync_reports_only_the_validation_reason(monkeypatch, page, reason):
    from api.tasks import managed_rentals as sync

    config = SimpleNamespace(id=9, organization_id=5, provider="plivo")
    monkeypatch.setattr(sync, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(
        sync.db_client,
        "managed_rental_configurations",
        AsyncMock(side_effect=[[config], []]),
    )
    monkeypatch.setattr(
        sync.mps_service_key_client, "managed_rental_page", AsyncMock(return_value=page)
    )
    cleanup = AsyncMock()
    monkeypatch.setattr(sync.db_client, "clear_stale_number_reservations", cleanup)
    warning = Mock()
    monkeypatch.setattr(sync.logger, "warning", warning)
    await sync.sync_managed_rentals(
        {"redis": AsyncMock(get=AsyncMock(return_value=None))}
    )
    assert warning.call_args.args[1:] == (config.id, reason)
    cleanup.assert_not_awaited()


async def test_poll_resumes_after_slow_tenant_and_wraps(monkeypatch):
    from api.tasks import managed_rentals as sync

    monkeypatch.setattr(sync, "DEPLOYMENT_MODE", "saas")
    configs = [
        SimpleNamespace(id=i, organization_id=i, provider="plivo") for i in (1, 2, 3)
    ]
    monkeypatch.setattr(
        sync.db_client,
        "managed_rental_configurations",
        AsyncMock(side_effect=lambda after: [c for c in configs if c.id > after]),
    )
    pages = AsyncMock(
        side_effect=[
            MPSUnavailableError("sync_managed_numbers", status_code=502),
            {"rentals": []},
            {"rentals": []},
            {"rentals": []},
        ]
    )
    monkeypatch.setattr(sync.mps_service_key_client, "managed_rental_page", pages)
    monkeypatch.setattr(sync.db_client, "clear_stale_number_reservations", AsyncMock())
    warning = Mock()
    monkeypatch.setattr(sync.logger, "warning", warning)
    redis = AsyncMock(get=AsyncMock(return_value=None))
    clock = iter([0, 0, sync._SYNC_SECONDS])
    monkeypatch.setattr(sync, "monotonic", lambda: next(clock))
    await sync.sync_managed_rentals({"redis": redis})
    assert redis.set.await_args.args == (sync._CURSOR_KEY, 1)
    assert warning.call_args.args[2:] == ("sync_managed_numbers", 502)
    redis.get.return_value = b"1"
    monkeypatch.setattr(sync, "monotonic", lambda: 0)
    await sync.sync_managed_rentals({"redis": redis})
    assert [c.args[1] for c in pages.await_args_list] == [1, 2, 3, 1]
    redis.delete.assert_awaited_once_with(sync._CURSOR_KEY)


@pytest.mark.parametrize("refused", [True, False])
async def test_disabled_sales_only_allow_finishing_a_reserved_attempt(
    org, mps, monkeypatch, refused
):
    # The original request may have stopped before it reached MPS.
    pending = await org.db.reserve_number_purchase(
        org.id, org.config.id, NUMBER, KEY, "Sales", allow_new=True
    )
    monkeypatch.setattr(constants, "MANAGED_PLIVO_ENABLED", False)
    with pytest.raises(HTTPException) as wrong_key:
        await _buy(org, key="fresh-purchase-key")
    assert wrong_key.value.status_code == 409
    with pytest.raises(HTTPException) as new_number:
        await routes.purchase_phone_number(
            org.config.id,
            PhoneNumberPurchaseRequest(number="+14155550199", idempotency_key=KEY),
            org.user,
        )
    assert new_number.value.status_code == 409
    mps.buy.assert_not_awaited()
    if refused:
        mps.buy.side_effect = MPSRequestRejectedError(
            "buy_managed_number",
            status_code=409,
            code="purchase_failed",
            message="Refunded",
        )
        with pytest.raises(HTTPException) as error:
            await _buy(org)
        assert error.value.detail["error"] == "purchase_failed"
    else:
        result = await _buy(org)
        assert result.id == pending.id and result.is_active
        await routes.delete_phone_number(org.config.id, result.id, org.user)
        mps.release.assert_awaited_once()
    mps.buy.assert_awaited_once()
    assert mps.buy.await_args.kwargs["idempotency_key"] == KEY
    assert await org.db.list_phone_numbers_for_config(org.config.id) == []
    await routes.delete_telephony_configuration(org.config.id, org.user)


async def test_purchase_matches_equivalent_provider_number_format(org, mps):
    mps.buy.return_value = {**RENTAL, "number": "1 (415) 555-0100"}
    result = await _buy(org)
    assert result.address_normalized == NUMBER
    assert result.extra_metadata["provider"]["rental"]["rental_id"] == "rental-1"


async def test_only_complete_poll_can_clear_old_unmatched_reservations(
    org, mps, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from api.tasks import managed_rentals as sync

    pending = await org.db.reserve_number_purchase(
        org.id, org.config.id, NUMBER, KEY, "Sales", allow_new=True
    )
    pages = AsyncMock(
        side_effect=[
            {"rentals": []},  # Still inside the purchase window.
            {"rentals": [], "next_cursor": 100},
            MPSUnavailableError("sync_managed_numbers"),
            {"rentals": [{**RENTAL, "status": "purchasing", "number": NUMBER[1:]}]},
            {"rentals": [{**RENTAL, "status": "failed"}]},
        ]
    )
    monkeypatch.setattr(sync.mps_service_key_client, "managed_rental_page", pages)
    await sync._sync_configuration(org.config)
    assert await org.db.get_phone_number_for_config(pending.id, org.config.id)
    monkeypatch.setattr(
        sync,
        "datetime",
        Mock(now=Mock(return_value=datetime.now(UTC) + timedelta(hours=1))),
    )
    with pytest.raises(MPSUnavailableError):
        await sync._sync_configuration(org.config)
    assert await org.db.get_phone_number_for_config(pending.id, org.config.id)
    await sync._sync_configuration(org.config)
    assert await org.db.get_phone_number_for_config(pending.id, org.config.id)
    await sync._sync_configuration(org.config)
    assert await org.db.get_phone_number_for_config(pending.id, org.config.id) is None
    await routes.delete_telephony_configuration(org.config.id, org.user)
    mps.buy.assert_not_awaited()


async def test_retry_prevents_earlier_sweep_discarding_the_reservation(org):
    from datetime import UTC, datetime

    pending = await org.db.reserve_number_purchase(
        org.id, org.config.id, NUMBER, KEY, None, allow_new=True
    )
    cutoff = datetime.now(UTC)
    await org.db.reserve_number_purchase(
        org.id, org.config.id, NUMBER, KEY, None, allow_new=False
    )
    await org.db.clear_stale_number_reservations(
        org.config.id, org.id, before=cutoff, live_numbers=set()
    )
    assert await org.db.get_phone_number_for_config(pending.id, org.config.id)
