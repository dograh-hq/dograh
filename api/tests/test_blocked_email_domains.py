import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from api.services.auth import blocked_email_domains as blocklist
from api.services.auth import depends as auth_depends
from api.services.authz import context as authz_context
from api.services.authz.permissions import Perm


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setattr(blocklist, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(blocklist, "AUTH_PROVIDER", "stack")
    monkeypatch.setattr(blocklist, "DOGRAH_MPS_SECRET_KEY", "backend-secret")
    domains = blocklist.BlockedEmailDomains()
    domains._fetch = AsyncMock(return_value=frozenset({"blocked.example"}))
    monkeypatch.setattr(blocklist, "blocked_email_domains", domains)
    return domains


def key_owner(email="p@allowed.example"):
    return SimpleNamespace(id=7, provider_id="stack-7", email=email)


def stack_email(monkeypatch, email):
    lookup = AsyncMock(return_value={"id": "stack-7", "primary_email": email})
    monkeypatch.setattr(blocklist.stackauth, "get_user_by_id", lookup)
    return lookup


async def test_blocks_the_domain_and_its_subdomains_only(hosted):
    assert await hosted.blocks("person@blocked.example")
    assert await hosted.blocks("Person@Mail.BLOCKED.example")
    assert not await hosted.blocks("person@notblocked.example")
    assert not await hosted.blocks("person@example")
    assert not await hosted.blocks(None)
    hosted._fetch.assert_awaited_once()


async def test_unicode_and_punycode_match_the_same_mps_domain(hosted):
    hosted._fetch.return_value = frozenset({"xn--bcher-kva.de", "xn--fa-hia.de"})
    assert await hosted.blocks("person@BÜCHER.de")
    assert await hosted.blocks("person@mail.bücher.de")
    assert await hosted.blocks("person@XN--BCHER-KVA.DE.")
    assert await hosted.blocks("person@faß.de")
    assert not await hosted.blocks("person@fass.de")
    assert not await hosted.blocks("person@otherbücher.de")


@pytest.mark.parametrize("dot", [".", "\u3002", "\uff0e", "\uff61"])
async def test_invalid_unicode_subdomain_still_checks_the_parent(hosted, dot):
    hosted._fetch.return_value = frozenset({"blocked.example", "xn--bcher-kva.de"})
    assert await hosted.blocks(f"person@☃{dot}blocked.example")
    assert await hosted.blocks(f"person@☃{dot}bücher.de")
    assert not await hosted.blocks(f"person@☃{dot}notblocked.example")


async def test_refreshes_after_a_minute_and_keeps_the_last_list_on_failure(
    hosted, monkeypatch
):
    clock = [1000.0]
    monkeypatch.setattr(blocklist.time, "monotonic", lambda: clock[0])
    assert await hosted.blocks("person@blocked.example")

    hosted._fetch.side_effect = RuntimeError("MPS unavailable")
    clock[0] += blocklist.REFRESH_SECONDS
    assert await hosted.blocks("person@blocked.example")
    assert hosted._fetch.await_count == 2

    hosted._fetch.side_effect = None
    hosted._fetch.return_value = frozenset()
    clock[0] += blocklist.REFRESH_SECONDS - 1
    assert await hosted.blocks("person@blocked.example")
    clock[0] += 1
    assert not await hosted.blocks("person@blocked.example")


async def test_concurrent_callers_wait_for_the_first_fetch(hosted):
    release = asyncio.Event()

    async def slow_fetch():
        await release.wait()
        return frozenset({"blocked.example"})

    hosted._fetch = AsyncMock(side_effect=slow_fetch)
    callers = [
        asyncio.create_task(hosted.blocks(f"person{n}@blocked.example"))
        for n in range(3)
    ]
    await asyncio.sleep(0)
    release.set()

    assert await asyncio.gather(*callers) == [True, True, True]
    hosted._fetch.assert_awaited_once()


async def test_self_hosted_deployments_have_no_list(hosted, monkeypatch):
    monkeypatch.setattr(blocklist, "DEPLOYMENT_MODE", "oss")
    lookup = stack_email(monkeypatch, "p@blocked.example")

    assert not await hosted.blocks("person@blocked.example")
    await blocklist.refuse_blocked_key_owner(key_owner("p@blocked.example"))
    hosted._fetch.assert_not_awaited()
    lookup.assert_not_awaited()


@pytest.mark.parametrize("status", [200, 500])
async def test_the_list_is_read_from_mps_with_the_backend_secret(monkeypatch, status):
    requests = []

    def mps(request):
        requests.append(request)
        return httpx.Response(status, json={"domains": ["blocked.example"]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        blocklist.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(mps), **kwargs),
    )
    monkeypatch.setattr(blocklist, "MPS_API_URL", "https://mps.test")
    monkeypatch.setattr(blocklist, "DOGRAH_MPS_SECRET_KEY", "backend-secret")

    if status == 200:
        domains = await blocklist.BlockedEmailDomains()._fetch()
        assert domains == frozenset({"blocked.example"})
    else:
        with pytest.raises(httpx.HTTPStatusError):
            await blocklist.BlockedEmailDomains()._fetch()
    assert str(requests[0].url) == "https://mps.test/api/v1/email-blocklist/domains"
    assert requests[0].headers["X-Secret-Key"] == "backend-secret"


async def test_a_blocked_stack_user_is_refused_before_anything_is_created(
    hosted, monkeypatch
):
    monkeypatch.setattr(auth_depends, "AUTH_PROVIDER", "stack")
    monkeypatch.setattr(
        auth_depends.stackauth,
        "get_user",
        AsyncMock(return_value={"id": "u1", "primary_email": "p@blocked.example"}),
    )
    create = AsyncMock()
    monkeypatch.setattr(
        auth_depends.db_client, "get_or_create_user_by_provider_id", create
    )

    with pytest.raises(HTTPException) as refused:
        await auth_depends.get_user(authorization="Bearer token")

    assert refused.value.status_code == 403
    create.assert_not_awaited()


async def test_a_key_owner_is_checked_against_the_email_stack_holds_now(
    hosted, monkeypatch
):
    # The stored email predates a change in Stack the owner never signed in after.
    monkeypatch.setattr(
        auth_depends.db_client,
        "validate_api_key",
        AsyncMock(return_value=SimpleNamespace(created_by=7, organization_id=3)),
    )
    monkeypatch.setattr(
        auth_depends.db_client, "get_user_by_id", AsyncMock(return_value=key_owner())
    )
    lookup = stack_email(monkeypatch, "p@blocked.example")

    for _ in range(2):
        with pytest.raises(HTTPException) as refused:
            await auth_depends.get_user(x_api_key="dgr_key")
        assert refused.value.status_code == 403

    lookup.assert_awaited_once_with("stack-7")


async def test_the_stored_email_stands_in_while_stack_cannot_answer(
    hosted, monkeypatch
):
    monkeypatch.setattr(
        blocklist.stackauth,
        "get_user_by_id",
        AsyncMock(side_effect=RuntimeError("Stack unavailable")),
    )

    await blocklist.refuse_blocked_key_owner(key_owner())
    with pytest.raises(HTTPException):
        await blocklist.refuse_blocked_key_owner(
            SimpleNamespace(id=8, provider_id="stack-8", email="q@blocked.example")
        )


async def test_concurrent_requests_of_one_owner_share_a_stack_lookup(
    hosted, monkeypatch
):
    release = asyncio.Event()

    async def slow_lookup(_):
        await release.wait()
        return {"primary_email": "p@blocked.example"}

    lookup = AsyncMock(side_effect=slow_lookup)
    monkeypatch.setattr(blocklist.stackauth, "get_user_by_id", lookup)
    callers = [asyncio.create_task(hosted.owner_email(key_owner())) for _ in range(3)]
    await asyncio.sleep(0)
    callers[0].cancel()  # one caller going away leaves the others' lookup alone
    release.set()

    assert await asyncio.gather(*callers[1:]) == ["p@blocked.example"] * 2
    lookup.assert_awaited_once_with("stack-7")


async def test_a_public_agent_key_of_a_blocked_owner_is_refused_first(
    hosted, monkeypatch
):
    monkeypatch.setattr(
        blocklist.db_client, "get_user_by_id", AsyncMock(return_value=key_owner())
    )
    stack_email(monkeypatch, "p@blocked.example")
    role = AsyncMock(return_value="owner")
    monkeypatch.setattr(authz_context, "_stored_role", role)

    with pytest.raises(HTTPException) as refused:
        await authz_context.ensure_api_key_permission(
            SimpleNamespace(created_by=7, organization_id=3), Perm.CALLS_CREATE
        )

    assert refused.value.status_code == 403
    role.assert_not_awaited()
