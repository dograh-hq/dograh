"""Access rules that are easy to lose: each test names the gap it closes."""

import ast
from pathlib import Path

import pytest
from pydantic import ValidationError

from api.routes.s3_signed_url import (
    _extract_legacy_workflow_run_id,
    _extract_org_id_from_key,
    _permission_for_key,
)
from api.schemas.membership import InvitationSignupRequest
from api.services.authz.permissions import Perm
from api.services.membership.naming import (
    MAX_WORKSPACE_NAME_LENGTH,
    clean_workspace_name,
    default_workspace_name,
    display_workspace_name,
)

MCP_TOOLS = Path(__file__).resolve().parents[1] / "mcp_server" / "tools"
# Tools that return only product documentation, never workspace data.
MCP_TOOLS_WITHOUT_WORKSPACE_DATA = {
    "docs_search.py",
    "node_types.py",
    "voice_prompting_guide.py",
    "workflow_authoring_guide.py",
}


def test_mcp_tools_that_touch_workspace_data_name_a_permission():
    """MCP tools bypass the HTTP routes, so their role check is this argument."""
    missing = []
    for path in MCP_TOOLS.glob("*.py"):
        if path.name in MCP_TOOLS_WITHOUT_WORKSPACE_DATA:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", None) == "authenticate_mcp_request"
                and not node.args
            ):
                missing.append(f"{path.name}:{node.lineno}")
    assert not missing, f"authenticate_mcp_request() without a permission: {missing}"


def test_noveum_call_audio_is_call_content_of_its_run():
    key = "recordings/42/noveum/user/3f2c.wav"
    # 42 is a run id. Reading it as a workspace id would authorise workspace 42.
    assert _extract_org_id_from_key(key) is None
    assert _extract_legacy_workflow_run_id(key) == 42
    assert _permission_for_key(key) is Perm.CALLS_CONTENT_READ


def test_agent_recordings_stay_workspace_scoped():
    key = "recordings/7/rec_abc/greeting.wav"
    assert _extract_org_id_from_key(key) == 7
    assert _permission_for_key(key) is Perm.WORKFLOWS_READ


def test_default_workspace_name_is_one_the_rename_rule_accepts():
    assert (
        default_workspace_name("  Ada   Lovelace ", None) == "Ada Lovelace's workspace"
    )
    assert default_workspace_name(None, "ada@example.com") == "ada's workspace"
    assert default_workspace_name(None, None) == "My workspace"
    long_name = default_workspace_name("A" * 200, None)
    assert len(long_name) == MAX_WORKSPACE_NAME_LENGTH
    assert clean_workspace_name(long_name) == long_name


def test_workspace_name_rules():
    assert clean_workspace_name("  Sales   team ") == "Sales team"
    with pytest.raises(ValueError):
        clean_workspace_name("   ")
    with pytest.raises(ValueError):
        clean_workspace_name("x" * (MAX_WORKSPACE_NAME_LENGTH + 1))
    assert display_workspace_name(None, 12) == "Workspace 12"
    assert display_workspace_name(" Sales ", 12) == "Sales"


def test_invitation_signup_rejects_a_password_bcrypt_cannot_hash():
    InvitationSignupRequest(token="t", password="p" * 72)
    with pytest.raises(ValidationError):
        InvitationSignupRequest(token="t", password="p" * 73)


def test_an_empty_ee_directory_is_not_the_enterprise_package(monkeypatch):
    import types

    from api.services import enterprise as seam

    monkeypatch.setattr(seam, "_registry", None)
    monkeypatch.setattr(
        seam.importlib,
        "import_module",
        lambda name: types.ModuleType(name),  # a namespace package has no __file__
    )
    registry = seam.enterprise()
    assert registry.installed is False
    assert registry.routers == []


def _context(role: str):
    from types import SimpleNamespace

    from api.services.authz.context import AuthContext
    from api.services.authz.permissions import permissions_for_role

    user = SimpleNamespace(id=1, selected_organization_id=1)
    return AuthContext(
        user=user, organization_id=1, role=role, permissions=permissions_for_role(role)
    )


async def _save_configuration(monkeypatch, role: str, **fields):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.routes import user as route

    preferences = SimpleNamespace(test_phone_number=None, timezone="UTC")
    saved = AsyncMock()
    monkeypatch.setattr(
        route,
        "get_resolved_ai_model_configuration",
        AsyncMock(return_value=SimpleNamespace(effective=None)),
    )
    monkeypatch.setattr(
        route, "get_organization_preferences", AsyncMock(return_value=preferences)
    )
    monkeypatch.setattr(route, "upsert_organization_preferences", saved)
    monkeypatch.setattr(route, "mask_user_config", lambda config: {})
    monkeypatch.setattr(
        route.db_client, "get_organization_by_id", AsyncMock(return_value=None)
    )
    context = _context(role)
    await route.update_user_configurations(
        route.UserConfigurationRequestResponseSchema(**fields),
        user=context.user,
        context=context,
    )
    return preferences, saved


async def test_an_editor_can_save_the_test_number_but_not_the_workspace_timezone(
    monkeypatch,
):
    from fastapi import HTTPException

    preferences, saved = await _save_configuration(
        monkeypatch, "editor", test_phone_number="+15550001", timezone="UTC"
    )
    assert preferences.test_phone_number == "+15550001"
    saved.assert_awaited_once()

    with pytest.raises(HTTPException) as denied:
        await _save_configuration(monkeypatch, "editor", timezone="Asia/Kolkata")
    assert denied.value.status_code == 403

    preferences, _ = await _save_configuration(
        monkeypatch, "admin", timezone="Asia/Kolkata"
    )
    assert preferences.timezone == "Asia/Kolkata"


async def test_previewing_prompts_from_a_real_call_needs_call_content(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from api.routes import workflow as route

    monkeypatch.setattr(
        route.db_client,
        "get_workflow",
        AsyncMock(return_value=SimpleNamespace(released_definition=None)),
    )
    monkeypatch.setattr(
        route.db_client, "get_draft_version", AsyncMock(return_value=None)
    )
    get_run = AsyncMock()
    monkeypatch.setattr(route.db_client, "get_workflow_run", get_run)
    context = _context("viewer")

    with pytest.raises(HTTPException) as denied:
        await route.preview_workflow_prompts(
            2,
            route.PromptPreviewRequest(sample_run_id=5),
            user=context.user,
            context=context,
        )
    assert denied.value.status_code == 403
    get_run.assert_not_awaited()


async def _key_check(monkeypatch, role, created_by=7):
    from types import SimpleNamespace

    from api.services.authz import context

    async def stored(user, organization_id):
        assert (user.id, organization_id) == (7, 3)
        return role

    monkeypatch.setattr(context, "_stored_role", stored)
    await context.ensure_api_key_permission(
        SimpleNamespace(created_by=created_by, organization_id=3), Perm.CALLS_CREATE
    )


async def test_a_public_agent_key_stops_working_when_its_creator_cannot_place_calls(
    monkeypatch,
):
    from fastapi import HTTPException

    await _key_check(monkeypatch, "editor")
    with pytest.raises(HTTPException) as removed:
        await _key_check(monkeypatch, None)
    assert removed.value.status_code == 401
    with pytest.raises(HTTPException) as demoted:
        await _key_check(monkeypatch, "viewer")
    assert demoted.value.status_code == 403
    # A key with no recorded creator has nobody to check.
    await _key_check(monkeypatch, None, created_by=None)


async def test_saving_only_the_test_number_does_not_need_org_manage(monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from api.routes import organization as route

    save = AsyncMock(return_value="saved")
    monkeypatch.setattr(route, "update_organization_preferences", save)
    editor = _context("editor")

    request = route.OrganizationPreferences(test_phone_number="+15550001")
    assert await route.save_preferences(request, editor.user, editor) == "saved"

    with pytest.raises(HTTPException) as denied:
        await route.save_preferences(
            route.OrganizationPreferences(timezone="Asia/Kolkata"), editor.user, editor
        )
    assert denied.value.status_code == 403
    viewer = _context("viewer")
    with pytest.raises(HTTPException):
        await route.save_preferences(request, viewer.user, viewer)


async def test_owner_cannot_be_the_default_member_role(monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from api.services.membership import service

    monkeypatch.setattr(service, "require_feature", AsyncMock())
    stored = AsyncMock()
    monkeypatch.setattr(service.db_client, "update_organization_profile", stored)

    with pytest.raises(HTTPException) as refused:
        await service.update_workspace_profile(
            _context("owner"), name=None, default_member_role="owner"
        )
    assert refused.value.status_code == 422
    stored.assert_not_awaited()
