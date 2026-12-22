"""Authenticating Cloudonix requests.

Inbound calls carry a Voice Application key that Cloudonix creates while
handling the application's first call. Transfer callbacks do not carry it.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from api.db.models import (
    OrganizationModel,
    TelephonyConfigurationModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.routes import telephony
from api.routes.organization import _credentials_for_display, _run_preprocess_hook
from api.services.telephony.factory import get_telephony_provider_by_id
from api.services.telephony.providers import cloudonix
from api.services.telephony.providers.cloudonix import (
    application_keys,
    routes,
)
from api.services.telephony.providers.cloudonix import (
    provider as provider_module,
)

DOMAIN_KEY = "XI-domain-key-000000000000000001"
APP_KEY = "XI-application-key-00000000000001"
OTHER_APP_KEY = "XI-application-key-00000000000002"
FIRST = {"application_id": 1, "key": APP_KEY}
SECOND = {"application_id": 2, "key": OTHER_APP_KEY}


@pytest.fixture
def remote(monkeypatch):
    """The keys Cloudonix would list, and whether we may ask for them."""
    remote = SimpleNamespace(
        fetch=AsyncMock(return_value=[FIRST]), allow=AsyncMock(return_value=True)
    )
    monkeypatch.setattr(provider_module, "fetch_application_keys", remote.fetch)
    monkeypatch.setattr(provider_module, "allow_key_lookup", remote.allow)
    return remote


@pytest.fixture
async def config(async_session, db_session):
    org = OrganizationModel(provider_id=f"cloudonix-{uuid4()}")
    async_session.add(org)
    await async_session.flush()
    row = TelephonyConfigurationModel(
        organization_id=org.id,
        provider="cloudonix",
        name="SIP",
        credentials={"domain_id": "acme.cloudonix.net", "bearer_token": DOMAIN_KEY},
    )
    async_session.add(row)
    await async_session.flush()
    return row


async def _inbound(config, key):
    provider = await get_telephony_provider_by_id(config.id, config.organization_id)
    headers = {} if key is None else {"x-cx-apikey": key}
    return await provider.verify_inbound_signature("", {}, headers)


async def test_first_call_learns_the_key_and_later_calls_reuse_it(
    config, remote, async_session
):
    assert await _inbound(config, APP_KEY)
    await async_session.refresh(config)
    assert config.credentials["application_keys"] == [FIRST]
    assert config.credentials["bearer_token"] == DOMAIN_KEY

    assert await _inbound(config, APP_KEY)
    remote.fetch.assert_awaited_once_with(DOMAIN_KEY, "acme.cloudonix.net")


@pytest.mark.parametrize("stored_domain", ["acme", "ACME.cloudonix.net"])
async def test_key_is_stored_for_a_domain_saved_in_another_spelling(
    config, remote, async_session, stored_domain
):
    config.credentials = {**config.credentials, "domain_id": stored_domain}
    await async_session.flush()
    assert await _inbound(config, APP_KEY)
    await async_session.refresh(config)
    assert config.credentials["application_keys"] == [FIRST]


async def test_keys_are_not_stored_on_a_configuration_moved_to_another_domain(
    config, remote, async_session
):
    async def moved_during_lookup(*args):
        config.credentials = {**config.credentials, "domain_id": "other"}
        await async_session.flush()
        return [FIRST]

    remote.fetch.side_effect = moved_during_lookup
    await _inbound(config, APP_KEY)
    await async_session.refresh(config)
    assert config.credentials["domain_id"] == "other"
    assert "application_keys" not in config.credentials


async def test_applications_on_one_domain_do_not_evict_each_other(config, remote):
    remote.fetch.return_value = [FIRST, SECOND]
    for key in (APP_KEY, OTHER_APP_KEY, APP_KEY, OTHER_APP_KEY):
        assert await _inbound(config, key)
    remote.fetch.assert_awaited_once()


async def test_refresh_drops_keys_cloudonix_no_longer_lists(config, remote):
    assert await _inbound(config, APP_KEY)
    remote.fetch.return_value = [SECOND]
    assert await _inbound(config, OTHER_APP_KEY)
    assert not await _inbound(config, APP_KEY)


async def test_forged_and_missing_keys_are_rejected(config, remote):
    assert not await _inbound(config, "forged")
    remote.fetch.reset_mock()
    for key in (None, ""):
        assert not await _inbound(config, key)
    remote.fetch.assert_not_awaited()


async def test_unreadable_or_rate_limited_lookup_fails_closed(config, remote):
    remote.fetch.return_value = None
    assert not await _inbound(config, APP_KEY)

    remote.fetch.reset_mock()
    remote.allow.return_value = False
    assert not await _inbound(config, APP_KEY)
    remote.fetch.assert_not_awaited()


async def test_call_is_accepted_when_the_key_cannot_be_stored(
    config, remote, monkeypatch
):
    monkeypatch.setattr(
        provider_module.db_client,
        "set_server_managed_credential",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    assert await _inbound(config, APP_KEY)


async def test_storing_keys_respects_tenant_and_concurrent_edits(
    config, db_session, async_session
):
    async def store(organization_id, token):
        return await db_session.set_server_managed_credential(
            config.id,
            organization_id,
            "application_keys",
            [FIRST],
            unless_changed={"bearer_token": token},
        )

    assert not await store(config.organization_id + 1, DOMAIN_KEY)
    assert not await store(config.organization_id, "replaced-meanwhile")
    await async_session.refresh(config)
    assert "application_keys" not in config.credentials
    assert await store(config.organization_id, DOMAIN_KEY)


async def test_save_refreshes_keys_and_a_new_domain_discards_them(monkeypatch):
    fetch = AsyncMock(return_value=[SECOND])
    monkeypatch.setattr(cloudonix, "fetch_application_keys", fetch)
    existing = {
        "domain_id": "acme.cloudonix.net",
        "domain_uuid": "uuid",
        "bearer_token": DOMAIN_KEY,
        "application_name": "voice",
        "application_keys": [FIRST],
    }
    edit = {k: existing[k] for k in ("domain_id", "bearer_token", "application_name")}
    forged = {**edit, "application_keys": [{"application_id": 9, "key": "mine"}]}

    saved = await _run_preprocess_hook("cloudonix", forged, existing)
    assert saved["application_keys"] == [SECOND]

    # Cloudonix being unreachable neither blocks the save nor loses the keys.
    fetch.return_value = None
    saved = await _run_preprocess_hook("cloudonix", forged, existing)
    assert saved["application_keys"] == [FIRST]

    monkeypatch.setattr(
        cloudonix, "_fetch_domain_uuid", AsyncMock(side_effect=lambda c: c)
    )
    moved = await _run_preprocess_hook(
        "cloudonix", {**edit, "domain_id": "other.cloudonix.net"}, existing
    )
    assert "application_keys" not in moved
    assert "application_keys" not in _credentials_for_display("cloudonix", existing)


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (
            200,
            [
                {"type": "application", "applicationId": 1, "active": True}
                | {"keyId": APP_KEY},
                {"type": "application", "applicationId": 2, "active": False}
                | {"keyId": "inactive"},
                {"type": "customer", "active": True, "keyId": DOMAIN_KEY},
                {"type": "application", "active": True, "keyId": None},
                "junk",
            ],
            [FIRST],
        ),
        (200, {"message": "unexpected"}, None),
        (403, [], None),
    ],
)
async def test_only_active_application_keys_are_read(
    monkeypatch, status, body, expected
):
    response = AsyncMock(status=status)
    response.json.return_value = body
    response.__aenter__.return_value = response
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.get = lambda url, headers: response
    monkeypatch.setattr(
        application_keys.aiohttp, "ClientSession", lambda **kwargs: session
    )
    assert await application_keys.fetch_application_keys(DOMAIN_KEY, "a") == expected


@pytest.fixture
async def transfer(config, async_session, monkeypatch, remote):
    """A transfer in progress on a configuration that knows its application key."""
    config.credentials = {**config.credentials, "application_keys": [FIRST]}
    workflow = WorkflowModel(name="agent", organization_id=config.organization_id)
    async_session.add(workflow)
    await async_session.flush()
    run = WorkflowRunModel(
        name="run",
        mode="cloudonix",
        workflow_id=workflow.id,
        initial_context={
            "provider": "cloudonix",
            "telephony_configuration_id": config.id,
        },
        gathered_context={"call_id": "caller"},
    )
    async_session.add(run)
    await async_session.flush()
    manager = AsyncMock()
    manager.get_transfer_context.return_value = SimpleNamespace(
        workflow_run_id=run.id,
        original_call_sid="caller",
        call_sid="destination",
        conference_name="conference",
    )
    monkeypatch.setattr(
        routes, "get_call_transfer_manager", AsyncMock(return_value=manager)
    )
    monkeypatch.setattr(routes, "_process_status_update", AsyncMock())

    app = FastAPI()
    app.include_router(telephony.router, prefix="/api/v1")
    provider = await get_telephony_provider_by_id(config.id, config.organization_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://api.test"
    ) as client:
        yield SimpleNamespace(
            client=client, manager=manager, provider=provider, run=run
        )


JOINED = {"StatusCallbackEvent": "participant-join", "Session": "destination"}


async def test_transfer_completes_whatever_key_cloudonix_sends(transfer):
    url = transfer.provider.build_callback_url("https://api.test", "transfer-result", 7)
    for headers in ({}, {"x-cx-apikey": "undocumented"}):
        response = await transfer.client.post(url, json=JOINED, headers=headers)
        assert response.json() == {"status": "completed"}
    assert transfer.manager.publish_transfer_event.await_count == 2


async def test_callback_token_is_bound_to_its_route_resource_and_domain(transfer):
    provider, client = transfer.provider, transfer.client
    base = "/api/v1/telephony/cloudonix/transfer-result/7"
    foreign = provider_module.CloudonixProvider(
        {"domain_id": "acme.cloudonix.net", "bearer_token": "another-key"}
    )
    for token in (
        "forged",
        "\u00e9",
        provider._callback_token("transfer-result", 8),
        provider._callback_token("status-callback", 7),
        foreign._callback_token("transfer-result", 7),
    ):
        # A valid key must not rescue a bad token.
        response = await client.post(
            f"{base}/{token}", json=JOINED, headers={"x-cx-apikey": APP_KEY}
        )
        assert response.status_code == 401
    transfer.manager.publish_transfer_event.assert_not_awaited()
    assert not provider_module.CloudonixProvider({}).verify_callback_token(
        "transfer-result", 7, "anything"
    )


@pytest.mark.parametrize(
    "key,status", [(DOMAIN_KEY, 200), (APP_KEY, 200), ("forged", 401), (None, 401)]
)
async def test_callbacks_without_a_token_need_one_of_the_domains_keys(
    transfer, key, status
):
    headers = {"x-cx-apikey": key} if key else {}
    root = "/api/v1/telephony/cloudonix"
    for path, body in (
        ("transfer-result/7", JOINED),
        (
            f"status-callback/{transfer.run.id}",
            {"token": "caller", "status": "ringing"},
        ),
        (
            "cdr",
            {"domain": "acme", "session": {"token": "caller"}, "disposition": "ANSWER"},
        ),
    ):
        response = await transfer.client.post(
            f"{root}/{path}", json=body, headers=headers
        )
        assert response.status_code == status, path


async def test_status_callback_accepts_its_signed_url(transfer):
    url = transfer.provider.build_callback_url(
        "https://api.test", "status-callback", transfer.run.id
    )
    response = await transfer.client.post(
        url, json={"token": "caller", "status": "ringing"}
    )
    assert response.json() == {"status": "success"}


async def test_transfer_dial_uses_the_signed_url_for_both_callbacks(monkeypatch):
    provider = provider_module.CloudonixProvider(
        {
            "domain_id": "acme",
            "bearer_token": DOMAIN_KEY,
            "from_numbers": ["+15550001111"],
        }
    )
    monkeypatch.setattr(
        provider_module,
        "get_backend_endpoints",
        AsyncMock(return_value=("https://api.test", "wss://api.test")),
    )
    response = AsyncMock(status=200)
    response.json.return_value = {"token": "destination"}
    response.__aenter__.return_value = response
    session = AsyncMock()
    session.__aenter__.return_value = session
    sent = {}
    session.post = lambda url, json, headers: sent.update(json) or response
    monkeypatch.setattr(provider_module.aiohttp, "ClientSession", lambda: session)

    await provider.transfer_call("+15550002222", "tx-1", "conference")

    url = provider.build_callback_url("https://api.test", "transfer-result", "tx-1")
    assert sent["callback"] == url
    assert f'statusCallback="{url}"' in sent["cxml"]


async def test_lookup_limiter_is_per_configuration_and_fails_closed(monkeypatch):
    counts = {}

    class Pipe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def set(self, name, value, ex, nx):
            counts.setdefault(name, value)

        def incr(self, name):
            counts[name] += 1
            self.count = counts[name]

        async def execute(self):
            return [True, self.count]

    redis = SimpleNamespace(pipeline=lambda transaction: Pipe())
    monkeypatch.setattr(application_keys, "_get_redis", AsyncMock(return_value=redis))
    allowed = [await application_keys.allow_key_lookup(1) for _ in range(12)]
    assert allowed == [True] * 10 + [False] * 2
    assert await application_keys.allow_key_lookup(2)

    monkeypatch.setattr(
        application_keys, "_get_redis", AsyncMock(side_effect=ConnectionError)
    )
    assert not await application_keys.allow_key_lookup(3)
