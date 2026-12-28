from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.services.auth import depends, management


@pytest.mark.parametrize("authorization", [None, "Bearer test"])
async def test_management_refuses_workspace_keys_before_auth(
    monkeypatch, authorization
):
    authenticate = AsyncMock()
    monkeypatch.setattr(depends, "get_workspace_user", authenticate)
    with pytest.raises(HTTPException) as exc:
        await management.get_session_user(authorization, "workspace-key")
    assert exc.value.status_code == 403
    authenticate.assert_not_awaited()


@pytest.mark.parametrize(
    "session", [None, depends.StackWorkspaceSession("other", "token", None)]
)
async def test_management_requires_a_matching_local_session(monkeypatch, session):
    monkeypatch.setattr(management, "AUTH_PROVIDER", "stack")
    fetch = AsyncMock()
    monkeypatch.setattr(management.stackauth, "workspace_request", fetch)
    token = depends.workspace_session.set(session)
    try:
        with pytest.raises(HTTPException) as exc:
            await management.get_management_user(SimpleNamespace(provider_id="me"))
        assert exc.value.status_code == 403
        fetch.assert_not_awaited()
    finally:
        depends.workspace_session.reset(token)


async def test_management_requires_a_direct_stack_session(monkeypatch):
    user = SimpleNamespace(id=11, provider_id="me", selected_organization_id=None)
    monkeypatch.setattr(management, "AUTH_PROVIDER", "stack")
    fetch = AsyncMock()
    monkeypatch.setattr(management.stackauth, "workspace_request", fetch)
    direct = {"user_id": "me", "is_current_session": True, "is_impersonation": False}
    token = depends.workspace_session.set(
        depends.StackWorkspaceSession("me", "token", None)
    )
    try:
        for items in (
            None,
            [],
            [direct, direct],
            [{}],
            [direct | {"user_id": "other"}],
            [direct | {"is_impersonation": True}],
            [direct | {"is_current_session": False}],
        ):
            fetch.return_value = {"items": items}
            with pytest.raises(HTTPException) as exc:
                await management.get_management_user(user)
            assert exc.value.status_code == 403
        fetch.return_value = {"items": [direct]}
        assert await management.get_management_user(user) is user
        fetch.assert_awaited_with(
            "GET", "/auth/sessions?user_id=me", None, token="token"
        )
        fetch.side_effect = HTTPException(502, "upstream details")
        with pytest.raises(HTTPException) as exc:
            await management.get_management_user(user)
        assert exc.value.status_code == 503
    finally:
        depends.workspace_session.reset(token)
