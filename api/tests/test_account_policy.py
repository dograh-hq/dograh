"""The deployment boundary must work with the private package absent."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from api.services import account_policy as policy
from api.services.content_access import record_access, record_runs

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def provider_cache():
    clear = policy._provider.cache_clear
    clear()
    yield
    clear()


async def test_customer_install_never_imports_hosted_policy(monkeypatch):
    load = Mock(side_effect=AssertionError("Unexpected private import"))
    monkeypatch.setattr(policy, "DEPLOYMENT_MODE", "oss")
    monkeypatch.setattr(policy, "import_module", load)
    await policy.start()
    await policy.require_session({}, None)
    await policy.require_provisioning("local", "team")
    await policy.require_creator(None, 1)
    await policy.consume("content", 1)
    await policy.stop()
    load.assert_not_called()


async def test_missing_hosted_policy_prevents_startup(monkeypatch):
    monkeypatch.setattr(policy, "DEPLOYMENT_MODE", "saas")
    monkeypatch.setattr(policy, "import_module", Mock(side_effect=ModuleNotFoundError))
    with pytest.raises(ModuleNotFoundError):
        await policy.start()


async def test_creator_is_bound_to_stored_ids(monkeypatch):
    monkeypatch.setattr(policy, "DEPLOYMENT_MODE", "saas")
    adapter = AsyncMock()
    monkeypatch.setattr(policy, "_provider", lambda: adapter)
    monkeypatch.setattr(
        policy.db_client,
        "get_organization_by_id",
        AsyncMock(return_value=SimpleNamespace(provider_id="team")),
    )
    owner = SimpleNamespace(id=3, provider_id="user")
    for creator in (None, 2):
        with pytest.raises(HTTPException) as denied:
            await policy.require_creator(creator, 1, owner=owner)
        assert denied.value.status_code == 403
    adapter.authorize.assert_not_awaited()
    await policy.require_creator(3, 1, owner=owner)
    adapter.authorize.assert_awaited_once_with(
        action="credential", user_id="user", team_id="team"
    )


async def test_content_audit_charges_each_visible_row_without_payload(monkeypatch):
    from api.services import content_access

    consume = AsyncMock()
    monkeypatch.setattr(policy, "consume", consume)
    audit = Mock()
    monkeypatch.setattr(content_access, "logger", audit)
    user = SimpleNamespace(id=4, selected_organization_id=7, api_key_id=8)
    context = SimpleNamespace(can_read_call_content=False)
    rows = [{"id": 2, "transcript": "private"}, SimpleNamespace(id=3)]
    await record_runs(user, context, rows)
    audit.bind.assert_not_called()
    context.can_read_call_content = True
    await record_runs(user, context, rows)
    consume.assert_awaited_once_with("content", 7, user=user, units=2)
    assert audit.bind.call_args.kwargs == dict(
        security_event="content_access",
        actor_user_id=4,
        api_key_id=8,
        organization_id=7,
        resource="workflow_run",
        object_ids=["2", "3"],
        action="content",
    )
    consume.side_effect = HTTPException(429)
    with pytest.raises(HTTPException):
        await record_access(user, "workflow", [12], action="export")
    audit.bind.assert_called_once()


async def test_audit_records_route_template_and_asgi_peer_only():
    from fastapi import Depends, FastAPI
    from httpx import ASGITransport, AsyncClient

    from api.services.content_access import audit_context, audit_fields

    app = FastAPI(dependencies=[Depends(audit_context)])

    @app.get("/downloads/{token}")
    async def fields():
        return audit_fields()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/downloads/sensitive?key=secret", headers={"X-Forwarded-For": "untrusted"}
        )
    assert response.json() == {
        "route": "/downloads/{token}",
        "peer_address": "127.0.0.1",
    }
    assert not audit_fields()


async def test_workspace_creation_cannot_contact_provider_before_budget(monkeypatch):
    from api.services.auth.stack_auth import stackauth

    monkeypatch.setattr(policy, "DEPLOYMENT_MODE", "saas")
    budget = AsyncMock(side_effect=HTTPException(429, "Limit"))
    monkeypatch.setattr(
        policy, "_provider", lambda: SimpleNamespace(provision_workspace=budget)
    )
    with pytest.raises(HTTPException) as denied:
        await stackauth.workspace_request(
            "POST", "/teams", {"creator_user_id": "creator"}, token=None
        )
    assert denied.value.status_code == 429
    budget.assert_awaited_once_with("creator", None)
