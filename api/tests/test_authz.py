"""Permission catalogue, the require() dependency, and call-content redaction."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from api.schemas.workflow import WorkflowRunResponseSchema
from api.services.auth.depends import get_user
from api.services.authz.context import (
    AuthContext,
    get_auth_context,
    require,
)
from api.services.authz.context import _stored_role as _real_stored_role
from api.services.authz.permissions import (
    ROLE_ORDER,
    ROLE_PERMISSIONS,
    Perm,
    Role,
    can_grant_role,
    permissions_for_role,
)
from api.services.authz.redaction import redact_run, redact_runs
from api.services.entitlements import ERROR_CODE_HEADER


def _context(role: str) -> AuthContext:
    return AuthContext(
        user=SimpleNamespace(id=1),
        organization_id=1,
        role=role,
        permissions=permissions_for_role(role),
    )


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------


def test_owner_holds_every_permission_and_admin_all_but_ownership():
    assert ROLE_PERMISSIONS[Role.OWNER] == frozenset(Perm)
    assert ROLE_PERMISSIONS[Role.ADMIN] == frozenset(Perm) - {Perm.ORG_OWNERSHIP}


def test_each_role_is_a_superset_of_the_one_below_it():
    for higher, lower in zip(ROLE_ORDER, ROLE_ORDER[1:]):
        assert ROLE_PERMISSIONS[lower] < ROLE_PERMISSIONS[higher], (higher, lower)


def test_editor_builds_and_runs_but_does_not_administer():
    editor = ROLE_PERMISSIONS[Role.EDITOR]
    assert {
        Perm.WORKFLOWS_WRITE,
        Perm.WORKFLOWS_PUBLISH,
        Perm.CALLS_CREATE,
        Perm.CALLS_CONTENT_READ,
        Perm.CAMPAIGNS_RUN,
    } <= editor
    assert not editor & {
        Perm.CREDENTIALS_MANAGE,
        Perm.TELEPHONY_MANAGE,
        Perm.MEMBERS_MANAGE,
        Perm.ORG_MANAGE,
        Perm.BILLING_READ,
        Perm.API_KEYS_MANAGE,
    }


def test_analyst_is_viewer_plus_call_content():
    assert ROLE_PERMISSIONS[Role.ANALYST] - ROLE_PERMISSIONS[Role.VIEWER] == {
        Perm.CALLS_CONTENT_READ
    }


def test_read_only_roles_cannot_change_anything():
    read_only = {
        Perm.WORKFLOWS_READ,
        Perm.CALLS_READ,
        Perm.CALLS_CONTENT_READ,
        Perm.CAMPAIGNS_READ,
        Perm.SETTINGS_READ,
        Perm.MEMBERS_READ,
    }
    assert ROLE_PERMISSIONS[Role.VIEWER] <= read_only
    assert ROLE_PERMISSIONS[Role.ANALYST] <= read_only


def test_unknown_role_grants_nothing():
    assert permissions_for_role("superhero") == frozenset()
    assert permissions_for_role(None) == frozenset()


def test_nobody_grants_a_role_above_their_own():
    owner, admin, editor = (
        ROLE_PERMISSIONS[role] for role in (Role.OWNER, Role.ADMIN, Role.EDITOR)
    )
    assert all(can_grant_role(owner, role) for role in Role)
    assert not can_grant_role(admin, Role.OWNER)
    assert can_grant_role(admin, Role.ADMIN)
    assert not can_grant_role(editor, Role.ADMIN)
    assert can_grant_role(editor, Role.VIEWER)


# ---------------------------------------------------------------------------
# require()
# ---------------------------------------------------------------------------


def _app(user) -> FastAPI:
    app = FastAPI()

    @app.get("/read")
    async def read(user=Depends(require(Perm.WORKFLOWS_READ))):
        return {"organization_id": user.selected_organization_id}

    @app.post("/write")
    async def write(user=Depends(require(Perm.WORKFLOWS_WRITE))):
        return {"ok": True}

    @app.get("/member")
    async def member(context: AuthContext = Depends(get_auth_context)):
        return {"role": context.role}

    app.dependency_overrides[get_user] = lambda: user
    return app


async def _request(app: FastAPI, method: str, path: str):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.request(method, path)


@pytest.mark.asyncio
async def test_require_allows_a_role_that_holds_the_permission():
    user = SimpleNamespace(id=1, selected_organization_id=7, organization_role="viewer")
    response = await _request(_app(user), "GET", "/read")
    assert response.status_code == 200
    assert response.json() == {"organization_id": 7}


@pytest.mark.asyncio
async def test_require_denies_a_role_without_the_permission():
    user = SimpleNamespace(id=1, selected_organization_id=7, organization_role="viewer")
    response = await _request(_app(user), "POST", "/write")
    assert response.status_code == 403
    assert response.headers[ERROR_CODE_HEADER] == "permission_denied"
    assert "workflows.write" in response.json()["detail"]


@pytest.mark.asyncio
async def test_a_user_whose_membership_is_gone_is_refused():
    """get_user sets the role to None when the membership row is missing."""
    user = SimpleNamespace(id=1, selected_organization_id=7, organization_role=None)
    response = await _request(_app(user), "GET", "/read")
    assert response.status_code == 403
    assert response.headers[ERROR_CODE_HEADER] == "not_a_member"


@pytest.mark.asyncio
async def test_a_user_with_no_workspace_is_refused():
    user = SimpleNamespace(id=1, selected_organization_id=None, organization_role=None)
    response = await _request(_app(user), "GET", "/member")
    assert response.status_code == 400
    assert response.json() == {"detail": "No organization selected"}
    assert response.headers[ERROR_CODE_HEADER] == "no_workspace"


@pytest.mark.asyncio
async def test_an_unknown_stored_role_can_do_nothing():
    user = SimpleNamespace(id=1, selected_organization_id=7, organization_role="ghost")
    assert (await _request(_app(user), "GET", "/member")).status_code == 200
    assert (await _request(_app(user), "GET", "/read")).status_code == 403


@pytest.mark.asyncio
async def test_role_falls_back_to_the_membership_table(monkeypatch):
    """A user object that did not come through get_user carries no role."""
    from api.services.authz import context as authz_context

    looked_up = []

    async def get_membership_role(user_id, organization_id):
        looked_up.append((user_id, organization_id))
        return "editor"

    monkeypatch.setattr(authz_context, "_stored_role", _real_stored_role)
    monkeypatch.setattr(
        authz_context.db_client, "get_membership_role", get_membership_role
    )
    user = SimpleNamespace(id=3, selected_organization_id=9)
    assert (await _request(_app(user), "POST", "/write")).status_code == 200
    assert looked_up == [(3, 9)]


@pytest.mark.asyncio
async def test_a_non_member_is_refused(monkeypatch):
    from api.services.authz import context as authz_context

    async def get_membership_role(user_id, organization_id):
        return None

    monkeypatch.setattr(authz_context, "_stored_role", _real_stored_role)
    monkeypatch.setattr(
        authz_context.db_client, "get_membership_role", get_membership_role
    )
    user = SimpleNamespace(id=3, selected_organization_id=9)
    response = await _request(_app(user), "GET", "/read")
    assert response.status_code == 403
    assert response.headers[ERROR_CODE_HEADER] == "not_a_member"


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

RUN = {
    "id": 5,
    "workflow_id": 2,
    "name": "call",
    "mode": "twilio",
    "created_at": "2026-01-01T00:00:00Z",
    "is_completed": True,
    "transcript_url": "transcripts/5.txt",
    "recording_url": "recordings/5.wav",
    "user_recording_url": "recordings/5/user.wav",
    "bot_recording_url": "recordings/5/bot.wav",
    "transcript_public_url": "https://x/public/download/workflow/tok/transcript",
    "recording_public_url": "https://x/public/download/workflow/tok/recording",
    "user_recording_public_url": "https://x/public/download/workflow/tok/user",
    "bot_recording_public_url": "https://x/public/download/workflow/tok/bot",
    "public_access_token": "tok",
    "cost_info": {"total_cost_usd": 0.12},
    "usage_info": {"call_duration_seconds": 42},
    "definition_id": 1,
    "initial_context": {
        "phone_number": "+15550001",
        "first_name": "Ada",
        "account_number": "991",
    },
    "gathered_context": {
        "mapped_call_disposition": "XFER",
        "call_tags": ["vip"],
        "extracted_variables": {"ssn": "123"},
        "tool_results": [{"secret": 1}],
        "trace_url": "https://langfuse/trace/1",
        "some_new_key": "added later",
    },
    "call_type": "outbound",
    "logs": {"realtime_feedback_events": ["hello"]},
    "annotations": {"note": "rude"},
}


async def test_members_with_call_content_see_everything_except_unconnected_trace_links(
    monkeypatch,
):
    monkeypatch.setattr(
        "api.db.db_client.get_configuration", AsyncMock(return_value=None)
    )
    for role in ("owner", "admin", "editor", "analyst"):
        visible = await redact_run(RUN, _context(role))
        gathered = RUN["gathered_context"].copy()
        del gathered["trace_url"]
        assert visible == {**RUN, "gathered_context": gathered}
        assert await redact_run(visible, _context(role)) is visible


async def test_viewer_gets_metadata_only():
    redacted = await redact_run(RUN, _context("viewer"))

    for field in (
        "transcript_url",
        "recording_url",
        "user_recording_url",
        "bot_recording_url",
        "transcript_public_url",
        "recording_public_url",
        "user_recording_public_url",
        "bot_recording_public_url",
        "public_access_token",
        "logs",
        "annotations",
    ):
        assert redacted[field] is None, field

    # How the call ended stays; what was said or derived from it goes. A key
    # nobody has classified yet is hidden by default.
    assert redacted["gathered_context"] == {
        "mapped_call_disposition": "XFER",
        "call_tags": ["vip"],
    }
    assert redacted["initial_context"] == {"phone_number": "+15550001"}

    # Metadata is untouched, and the original is not mutated.
    assert redacted["cost_info"] == RUN["cost_info"]
    assert redacted["usage_info"] == RUN["usage_info"]
    assert RUN["transcript_url"] == "transcripts/5.txt"


async def test_viewer_sees_share_source_without_private_label_or_other_annotations():
    annotations = {
        "embed": {"source": "share_link", "link_name": "Private", "link_id": 17},
        "note": "Private note",
    }
    run = WorkflowRunResponseSchema.model_validate({**RUN, "annotations": annotations})
    visible = await redact_run(run, _context("viewer"))
    assert visible.annotations == {"embed": {"source": "share_link"}}
    assert run.annotations == annotations


async def test_redaction_works_on_response_models():
    model = WorkflowRunResponseSchema.model_validate(RUN)
    [redacted] = await redact_runs([model], _context("viewer"))
    assert isinstance(redacted, WorkflowRunResponseSchema)
    assert redacted.transcript_url is None
    assert redacted.public_access_token is None
    assert redacted.logs is None
    assert redacted.gathered_context == {
        "mapped_call_disposition": "XFER",
        "call_tags": ["vip"],
    }
    assert redacted.cost_info == RUN["cost_info"]
    assert model.transcript_url == "transcripts/5.txt"


async def test_redaction_tolerates_runs_without_content():
    bare = {"id": 1, "gathered_context": None, "initial_context": None}
    assert await redact_run(bare, _context("viewer")) == bare


@pytest.mark.parametrize(
    ("headers", "protocols", "expected"),
    [
        ([], ["dograh.bearer", "browser-token"], ("Bearer browser-token", None)),
        ([(b"x-api-key", b"server-key")], [], (None, "server-key")),
    ],
)
async def test_websocket_credentials_outside_url(
    monkeypatch, headers, protocols, expected
):
    from unittest.mock import AsyncMock

    from fastapi import WebSocket

    from api.services.auth import depends

    authenticate = AsyncMock()
    monkeypatch.setattr(depends, "get_user", authenticate)
    ws = WebSocket(
        {"type": "websocket", "headers": headers, "subprotocols": protocols},
        AsyncMock(),
        AsyncMock(),
    )
    await depends.get_user_ws(ws, token=None, api_key=None)
    authenticate.assert_awaited_once_with(*expected)
