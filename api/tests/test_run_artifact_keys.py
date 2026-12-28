"""Run ownership and call-content permissions across a rolling storage upgrade."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from api.routes import public_download, s3_signed_url
from api.services import workflow_run_artifacts as artifacts
from api.services.authz.context import AuthContext
from api.services.authz.permissions import Perm, permissions_for_role
from api.utils.run_artifact_keys import build_run_artifact_key, parse_run_artifact_key
from api.utils.storage_keys import parse_upload_key

LEGACY = {
    "mixed.wav": "recordings/42.wav",
    "user.wav": "recordings/42/user.wav",
    "bot.wav": "recordings/42/bot.wav",
    "transcript.txt": "transcripts/42.txt",
    "noveum/tts/uuid-1.wav": "recordings/42/noveum/tts/uuid-1.wav",
}


def _context(role="analyst", *, superuser=False):
    user = SimpleNamespace(id=1, selected_organization_id=7, is_superuser=superuser)
    return AuthContext(user, 7, role, permissions_for_role(role))


@pytest.mark.parametrize(
    "role,key", [("admin", "campaigns/8/list.csv"), ("viewer", "transcripts/42.txt")]
)
async def test_installation_admin_has_no_storage_override(monkeypatch, role, key):
    context = _context(role, superuser=True)
    lookup = AsyncMock()
    sign = AsyncMock()
    monkeypatch.setattr(s3_signed_url.db_client, "get_workflow_run", lookup)
    monkeypatch.setattr(s3_signed_url.storage_fs, "aget_signed_url", sign)
    with pytest.raises(HTTPException) as exc:
        await s3_signed_url.get_signed_url(key, user=context.user, context=context)
    assert exc.value.status_code == 403
    lookup.assert_not_awaited()
    sign.assert_not_awaited()


@pytest.mark.parametrize("org", [None, 7])
@pytest.mark.parametrize("name", LEGACY)
async def test_call_artifacts_require_content_permission_and_run_lookup(
    monkeypatch, name, org
):
    key = LEGACY[name] if org is None else f"workflow-runs/7/42/{name}"
    if org is not None:
        assert build_run_artifact_key(42, name, org) == key
    assert parse_upload_key(key) is None
    assert parse_run_artifact_key(key).matches(42, 7, name)
    assert s3_signed_url._permission_for_key(key) is Perm.CALLS_CONTENT_READ
    log = Mock()
    monkeypatch.setattr(s3_signed_url, "logger", log)
    run = SimpleNamespace(storage_backend="s3", extra={})
    lookup = AsyncMock(return_value=run)
    monkeypatch.setattr(s3_signed_url.db_client, "get_workflow_run", lookup)
    storage = SimpleNamespace(
        aget_signed_url=AsyncMock(return_value="url"),
        aget_file_metadata=AsyncMock(return_value={"size": 3}),
    )
    backend = Mock(return_value=storage)
    monkeypatch.setattr(s3_signed_url, "get_storage_for_backend", backend)
    viewer = _context("viewer")
    with pytest.raises(HTTPException) as exc:
        await s3_signed_url.get_signed_url(key, user=viewer.user, context=viewer)
    assert exc.value.status_code == 403
    lookup.assert_not_awaited()
    backend.assert_not_called()

    analyst = _context()
    result = await s3_signed_url.get_signed_url(
        key, storage_backend="minio", user=analyst.user, context=analyst
    )
    assert result["url"] == "url"
    audit = log.bind.return_value
    audit.bind.return_value.info.assert_called_once()
    assert audit.bind.call_args.kwargs["security_event"] == "signed_url_issued"
    assert audit.bind.call_args.kwargs["workflow_run_id"] == 42
    assert key not in str(log.mock_calls)
    backend.assert_called_once_with("s3")
    lookup.assert_awaited_once_with(42, organization_id=7)
    assert (await s3_signed_url.get_file_metadata(key, user=analyst.user))[
        "metadata"
    ] == {"size": 3}
    storage.aget_file_metadata.assert_awaited_once_with(key)
    assert lookup.await_count == 2


@pytest.mark.parametrize(
    "key",
    [
        "workflow-runs/0/42/user.wav",
        "workflow-runs/7/042/user.wav",
        "workflow-runs/7/42/../mixed.wav",
        "workflow-runs/7/42/extra.wav",
        "workflow-runs/7/42/noveum/tts/../a.wav",
        "workflow-runs/7/42/noveum/tts/abc.mp3",
        "recordings/42/noveum/tts/abc.wav/nested",
        "recordings/42/noveum/user.wav",
        "recordings/42/extra.wav",
        "recordings/2147483648.wav",
        "transcripts/٠١.txt",
        "transcripts/" + "1" * 4500 + ".txt",
    ],
)
def test_invalid_paths_never_resolve_to_an_owner(key):
    assert parse_run_artifact_key(key) is None
    assert parse_upload_key(key) is None


@pytest.mark.parametrize(
    "superuser,embedded_org,found,status",
    [
        (False, 7, False, 403),
        (False, 8, True, 403),
        (True, 8, True, 403),
        (True, 7, False, 403),
    ],
)
async def test_forged_or_missing_run_denied_before_storage(
    monkeypatch, superuser, embedded_org, found, status
):
    context = _context(superuser=superuser)
    key = f"workflow-runs/{embedded_org}/42/transcript.txt"
    run = (
        SimpleNamespace(workflow=SimpleNamespace(organization_id=7)) if found else None
    )
    lookup = AsyncMock(return_value=run)
    monkeypatch.setattr(s3_signed_url.db_client, "get_workflow_run", lookup)
    storage = Mock()
    monkeypatch.setattr(s3_signed_url, "get_storage_for_backend", storage)
    for call in (
        s3_signed_url.get_signed_url(key, user=context.user, context=context),
        s3_signed_url.get_file_metadata(key, user=context.user),
    ):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == status
    lookup.assert_awaited_with(42, organization_id=7)
    storage.assert_not_called()


@pytest.mark.parametrize("org", [None, 0, -1])
def test_writer_requires_an_organization(org):
    with pytest.raises(ValueError, match="organization"):
        build_run_artifact_key(42, "mixed.wav", org)


async def test_stalled_recording_does_not_block_transcript_upload(monkeypatch):
    async def upload(key, data):
        if key.endswith("mixed.wav"):
            await asyncio.Event().wait()
        return True

    monkeypatch.setattr(artifacts, "ARTIFACT_UPLOAD_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        artifacts.db_client,
        "get_organization_id_by_workflow_run_id",
        AsyncMock(return_value=7),
    )
    update = AsyncMock()
    monkeypatch.setattr(artifacts.db_client, "update_workflow_run", update)
    monkeypatch.setattr(artifacts.storage_fs, "acreate_file_from_bytes", upload)
    async with asyncio.timeout(1):
        await artifacts.upload_workflow_run_artifacts(
            42, mixed_audio_wav=b"mixed", transcript_text="text"
        )
    update.assert_awaited_once()
    assert (
        update.await_args.kwargs["transcript_url"]
        == "workflow-runs/7/42/transcript.txt"
    )
    assert "recording_url" not in update.await_args.kwargs


async def test_writes_persist_and_public_links_resolve(monkeypatch):
    owner = AsyncMock(return_value=7)
    update = AsyncMock()
    upload = AsyncMock(return_value=True)
    monkeypatch.setattr(
        artifacts.db_client, "get_organization_id_by_workflow_run_id", owner
    )
    monkeypatch.setattr(artifacts.db_client, "update_workflow_run", update)
    monkeypatch.setattr(artifacts.storage_fs, "acreate_file_from_bytes", upload)
    await artifacts.upload_workflow_run_artifacts(
        42,
        mixed_audio_wav=b"mixed",
        user_audio_wav=b"user",
        bot_audio_wav=b"bot",
        transcript_text="text",
    )
    owner.assert_awaited_once_with(42)
    names = {
        "recording": "mixed.wav",
        "transcript": "transcript.txt",
        "user_recording": "user.wav",
        "bot_recording": "bot.wav",
    }
    keys = {t: f"workflow-runs/7/42/{name}" for t, name in names.items()}
    assert {c.args[0] for c in upload.await_args_list} == set(keys.values())
    run = SimpleNamespace(id=42, workflow=SimpleNamespace(organization_id=7))
    for c in update.await_args_list:
        assert c.kwargs["run_id"] == run.id
        vars(run).update(c.kwargs)

    monkeypatch.setattr(
        public_download.db_client,
        "get_workflow_run_by_public_token",
        AsyncMock(return_value=run),
    )
    log = Mock()
    monkeypatch.setattr(public_download, "logger", log)
    sign = AsyncMock(return_value="https://store.test/file?signature=secret")
    monkeypatch.setattr(
        public_download,
        "get_storage_for_backend",
        lambda _: SimpleNamespace(aget_signed_url=sign),
    )
    for kind, key in keys.items():
        response = await public_download.download_workflow_artifact(
            "token", kind, False
        )
        assert response.status_code == 302
        assert sign.await_args.kwargs["file_path"] == key
    for bad in (
        keys["user_recording"],
        "workflow-runs/8/42/transcript.txt",
        "workflow-runs/7/99/transcript.txt",
    ):
        run.transcript_url = bad
        with pytest.raises(HTTPException) as exc:
            await public_download.download_workflow_artifact(
                "token", "transcript", False
            )
        assert exc.value.status_code == 404
    assert sign.await_count == 4
    # The three rejected artifact requests also bind their audit context.
    assert log.bind.call_count == 7
    assert all(call.kwargs["workflow_run_id"] == 42 for call in log.bind.call_args_list)
    audit = log.bind.return_value
    assert audit.bind.return_value.info.call_count == 4
    assert (
        sum(
            call.kwargs.get("security_event") == "public_download_issued"
            for call in audit.bind.call_args_list
        )
        == 4
    )
    assert "token" not in str(log.mock_calls)
    assert "secret" not in str(log.mock_calls)

    # A historical track can coexist with a scoped transcript on one run.
    run.recording_url = LEGACY["mixed.wav"]
    await public_download.download_workflow_artifact("token", "recording", False)
    assert sign.await_args.kwargs["file_path"] == LEGACY["mixed.wav"]


async def test_missing_owner_never_falls_back_to_legacy_write(monkeypatch):
    monkeypatch.setattr(
        artifacts.db_client,
        "get_organization_id_by_workflow_run_id",
        AsyncMock(return_value=None),
    )
    upload = AsyncMock()
    monkeypatch.setattr(artifacts.storage_fs, "acreate_file_from_bytes", upload)
    with pytest.raises(ValueError, match="owner"):
        await artifacts.upload_workflow_run_artifacts(42, transcript_text="text")
    upload.assert_not_awaited()


async def test_mcp_transcript_reader_checks_stored_reference(monkeypatch):
    async def download(key, path):
        Path(path).write_text("hello")
        return True

    storage = SimpleNamespace(adownload_file=AsyncMock(side_effect=download))
    monkeypatch.setattr(artifacts, "get_storage_for_backend", lambda _: storage)

    async def read(key):
        return await artifacts.download_run_transcript_text(
            workflow_run_id=42,
            organization_id=7,
            transcript_url=key,
            storage_backend="s3",
        )

    for key in ("transcripts/42.txt", "workflow-runs/7/42/transcript.txt"):
        assert await read(key) == "hello"
    for key in (
        "transcripts/43.txt",
        "workflow-runs/8/42/transcript.txt",
        "workflow-runs/7/42/user.wav",
    ):
        with pytest.raises(artifacts.InvalidTranscriptReference):
            await read(key)
    assert storage.adownload_file.await_count == 2


async def test_chat_upload_uses_workflows_workspace_even_if_user_switches(
    db_session, monkeypatch
):
    from api.services.workflow.text_chat_session_service import (
        _upload_text_chat_transcript,
    )

    db = db_session
    user, _ = await db.get_or_create_user_by_provider_id("artifact_chat_user")
    home = await db.create_organization_with_owner(name="Chat", owner_user_id=user.id)
    other = await db.create_organization_with_owner(
        name="Current", owner_user_id=user.id
    )
    workflow = await db.create_workflow("Chat agent", {}, user.id, home.id)
    run = await db.create_workflow_run(
        "Chat", workflow.id, "textchat", user.id, organization_id=home.id
    )
    await db.update_user_selected_organization(user.id, other.id)
    upload = AsyncMock(return_value=True)
    monkeypatch.setattr(artifacts.storage_fs, "acreate_file_from_bytes", upload)
    await _upload_text_chat_transcript(
        run.id,
        [
            {
                "type": "rtf-bot-text",
                "payload": {"text": "Hello", "timestamp": "2026-08-05T10:00:00+00:00"},
            }
        ],
    )
    expected = f"workflow-runs/{home.id}/{run.id}/transcript.txt"
    upload.assert_awaited_once_with(
        expected, b"[2026-08-05T10:00:00+00:00] assistant: Hello\n"
    )
    assert (
        await db.get_workflow_run(run.id, organization_id=home.id)
    ).transcript_url == expected
    storage = SimpleNamespace(
        aget_signed_url=AsyncMock(return_value="https://store.test/file")
    )
    monkeypatch.setattr(public_download, "get_storage_for_backend", lambda _: storage)
    token = await db.ensure_public_access_token(run.id)
    response = await public_download.download_workflow_artifact(
        token, "transcript", False
    )
    assert response.status_code == 302
    assert storage.aget_signed_url.await_args.kwargs["file_path"] == expected

    monkeypatch.setattr(s3_signed_url, "get_storage_for_backend", lambda _: storage)
    user = await db.get_user_by_id(user.id)
    context = AuthContext(user, other.id, "owner", permissions_for_role("owner"))
    forged_path = f"workflow-runs/{other.id}/{run.id}/transcript.txt"
    with pytest.raises(HTTPException) as exc:
        await s3_signed_url.get_signed_url(forged_path, user=user, context=context)
    assert exc.value.status_code == 403
    storage.aget_signed_url.assert_awaited_once()
