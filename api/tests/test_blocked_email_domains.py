from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.services.auth import blocked_email_domains as blocklist
from api.services.auth import depends as auth_depends


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setattr(blocklist, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(blocklist, "DOGRAH_MPS_SECRET_KEY", "backend-secret")
    domains = blocklist.BlockedEmailDomains()
    domains._fetch = AsyncMock(return_value=frozenset({"blocked.example"}))
    return domains


async def test_blocks_the_domain_and_its_subdomains_only(hosted):
    assert await hosted.blocks("person@blocked.example")
    assert await hosted.blocks("Person@Mail.BLOCKED.example")
    assert not await hosted.blocks("person@notblocked.example")
    assert not await hosted.blocks("person@example")
    assert not await hosted.blocks(None)
    hosted._fetch.assert_awaited_once()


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


async def test_self_hosted_deployments_have_no_list(hosted, monkeypatch):
    monkeypatch.setattr(blocklist, "DEPLOYMENT_MODE", "oss")
    assert not await hosted.blocks("person@blocked.example")
    hosted._fetch.assert_not_awaited()


async def test_a_blocked_stack_user_is_refused_before_anything_is_created(monkeypatch):
    monkeypatch.setattr(auth_depends, "AUTH_PROVIDER", "stack")
    monkeypatch.setattr(
        auth_depends.stackauth,
        "get_user",
        AsyncMock(return_value={"id": "u1", "primary_email": "p@blocked.example"}),
    )
    monkeypatch.setattr(
        blocklist.blocked_email_domains, "blocks", AsyncMock(return_value=True)
    )
    create = AsyncMock()
    monkeypatch.setattr(
        auth_depends.db_client, "get_or_create_user_by_provider_id", create
    )

    with pytest.raises(HTTPException) as refused:
        await auth_depends.get_user(authorization="Bearer token")

    assert refused.value.status_code == 403
    create.assert_not_awaited()


async def test_an_api_key_of_a_blocked_user_is_refused(monkeypatch):
    monkeypatch.setattr(
        auth_depends.db_client,
        "validate_api_key",
        AsyncMock(return_value=SimpleNamespace(created_by=7, organization_id=3)),
    )
    monkeypatch.setattr(
        auth_depends.db_client,
        "get_user_by_id",
        AsyncMock(return_value=SimpleNamespace(id=7, email="p@blocked.example")),
    )
    blocks = AsyncMock(return_value=True)
    monkeypatch.setattr(blocklist.blocked_email_domains, "blocks", blocks)

    with pytest.raises(HTTPException) as refused:
        await auth_depends.get_user(x_api_key="dgr_key")

    assert refused.value.status_code == 403
    blocks.assert_awaited_once_with("p@blocked.example")
