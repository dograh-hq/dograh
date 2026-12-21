"""Storage ownership on cached reads, signed downloads and upload requests.

All files and rows are synthetic. No external storage or embedding API is used.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException

from api.routes import campaign, s3_signed_url, workflow, workflow_recording
from api.routes.s3_signed_url import _extract_org_id_from_key
from api.schemas.workflow_recording import (
    BatchRecordingCreateRequestSchema,
    BatchRecordingUploadRequestSchema,
)
from api.services.authz.permissions import permissions_for_role
from api.services.campaign.sources import csv as csv_source
from api.services.filesystem.errors import storage_error_details
from api.services.filesystem.minio import MinioFileSystem
from api.services.pipecat import recording_audio_cache as cache
from api.utils import storage_keys


@pytest.mark.parametrize("read_audio", [True, False], ids=["playback", "warming"])
async def test_authorize_before_using_cache(monkeypatch, read_audio):
    row = SimpleNamespace(
        id=8, organization_id=42, storage_key="recordings/7/abc/clip.wav"
    )
    hit = Mock(return_value=b"sample" if read_audio else b"")
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(cache, "_read_cached_recording", hit)
    monkeypatch.setattr(cache, "_download_and_convert", fetch)
    result = await cache._get_recording_audio(row, 16000, None, read_audio=read_audio)
    assert (result, hit.call_count, fetch.await_count) == (None, 0, 0)


def test_recording_validation_agrees_with_signer():
    key = "recordings/42/old.name/menu.wav"
    assert _extract_org_id_from_key(key) is None
    assert not storage_keys.is_organization_recording_key(key, 42)


async def test_disk_cache_respects_key_scope(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "CACHE_DIR", str(tmp_path))
    record = SimpleNamespace(
        id=8,
        organization_id=42,
        recording_id="welcome",
        storage_key="recordings/7/abc/clip.wav",
        storage_backend="s3",
    )
    Path(cache._cache_path(42, 8, 16000)).write_bytes(b"synthetic PCM")
    assert await cache._get_recording_audio(record, 16000, None) is None


async def test_batch_cannot_register_another_recording_upload(monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(workflow_recording.db_client, "create_recording", create)
    request = BatchRecordingCreateRequestSchema(
        recordings=[
            {
                "recording_id": name,
                "storage_key": "recordings/42/first/hi.wav",
                "transcript": "hi",
            }
            for name in ("first", "second")
        ]
    )
    with pytest.raises(HTTPException) as exc:
        await workflow_recording.create_recordings(
            request, user=SimpleNamespace(id=1, selected_organization_id=42)
        )
    assert exc.value.status_code == 400
    create.assert_not_awaited()


@pytest.mark.parametrize(
    "key", ["recordings/42/first/hi.wav", "recordings/42/99/first/hi.wav"]
)
async def test_renamed_and_older_recordings_can_still_play(monkeypatch, key):
    row = SimpleNamespace(
        id=8, organization_id=42, recording_id="new_name", storage_key=key
    )
    monkeypatch.setattr(cache, "_read_cached_recording", Mock(return_value=b"pcm"))
    assert _extract_org_id_from_key(key) == 42
    assert await cache._get_recording_audio(row, 16000, None) == b"pcm"


async def test_csv_import_preserves_legacy_decoding_and_strips_bom(monkeypatch):
    async def download(_key, path):
        Path(path).write_bytes(
            b"\xef\xbb\xbfphone_number,name\r\n+12125551234,Ren\xe9\r\n"
        )
        return True

    monkeypatch.setattr(csv_source.storage_fs, "adownload_file", download)
    rows = await csv_source.CSVSyncService()._fetch_csv_data("campaigns/42/a.csv")
    assert rows == [["phone_number", "name"], ["+12125551234", "Ren\ufffd"]]


def test_storage_error_details_include_code_and_frames_without_private_data():
    try:
        raise ClientError(
            {
                "Error": {
                    "Code": "AccessDenied",
                    "Message": "https://storage.test/?signature=secret",
                }
            },
            "GetObject",
        )
    except ClientError as exc:
        details = storage_error_details(exc)
    assert "AccessDenied" in details
    assert (
        "test_storage_error_details_include_code_and_frames_without_private_data"
        in details
    )
    assert "secret" not in details


async def test_csv_download_failure_does_not_expose_urls(monkeypatch):
    sign = AsyncMock()
    download = AsyncMock(
        side_effect=OSError("https://storage.test/file?signature=secret")
    )
    log = Mock()
    monkeypatch.setattr(csv_source, "logger", log)
    monkeypatch.setattr(csv_source.storage_fs, "aget_signed_url", sign)
    monkeypatch.setattr(csv_source.storage_fs, "adownload_file", download)
    result = await csv_source.CSVSyncService().validate_source("campaigns/42/a.csv", 42)
    assert not result.is_valid
    assert "secret" not in result.error.message
    assert "OSError" in str(log.mock_calls)
    assert "_fetch_csv_data" in str(log.mock_calls)
    assert "secret" not in str(log.mock_calls)
    sign.assert_not_awaited()


async def test_campaign_download_and_sync_reject_bad_path(monkeypatch):
    row = SimpleNamespace(
        organization_id=42,
        source_type="csv",
        source_id="campaigns/42/../7/contacts.csv",
    )
    db = SimpleNamespace(
        get_campaign=AsyncMock(return_value=row),
        get_campaign_by_id=AsyncMock(return_value=row),
    )
    fs = SimpleNamespace(aget_signed_url=AsyncMock(), adownload_file=AsyncMock())
    for module in (campaign, csv_source):
        monkeypatch.setattr(module, "db_client", db)
        monkeypatch.setattr(module, "storage_fs", fs)
    with pytest.raises(HTTPException) as exc:
        await campaign.get_campaign_source_download_url(
            1, user=SimpleNamespace(selected_organization_id=42)
        )
    assert exc.value.status_code == 403
    with pytest.raises(ValueError):
        await csv_source.CSVSyncService().sync_source_data(1)
    fs.aget_signed_url.assert_not_awaited()
    fs.adownload_file.assert_not_awaited()


async def test_minio_preserves_literal_filename_in_upload_and_download():
    # Exercise URL construction without initializing an external bucket.
    fs = SimpleNamespace(public_endpoint="https://store.test", bucket_name="bucket")
    key = "recordings/7/greeting/hi #1?%20.wav"
    expected = "https://store.test/bucket/recordings/7/greeting/hi%20%231%3F%2520.wav"
    assert await MinioFileSystem.aget_presigned_put_url(fs, key) == expected
    assert await MinioFileSystem.aget_signed_url(fs, key) == expected


async def test_invalid_filenames_rejected_across_upload_routes(monkeypatch):
    user = SimpleNamespace(id=1, selected_organization_id=42)
    fs = SimpleNamespace(aget_presigned_put_url=AsyncMock())
    for module in (workflow_recording, workflow, s3_signed_url):
        monkeypatch.setattr(module, "storage_fs", fs)
    monkeypatch.setattr(
        workflow.db_client, "get_workflow", AsyncMock(return_value=object())
    )
    requests = [
        (
            workflow_recording.get_upload_urls,
            BatchRecordingUploadRequestSchema(
                files=[
                    {"filename": "valid.wav", "file_size": 2},
                    {"filename": "a/b.wav", "file_size": 2},
                ]
            ),
        ),
        (
            workflow.get_ambient_noise_upload_url,
            workflow.AmbientNoiseUploadRequest(
                workflow_id=1, filename="a\\b.wav", file_size=2
            ),
        ),
        (
            s3_signed_url.get_presigned_upload_url,
            s3_signed_url.PresignedUploadUrlRequest(file_name="a/b.csv", file_size=2),
        ),
    ]
    for route, request in requests:
        with pytest.raises(HTTPException) as exc:
            await route(request, user=user)
        assert exc.value.status_code == 400
    fs.aget_presigned_put_url.assert_not_awaited()


async def test_signed_document_download_requires_an_active_exact_match(monkeypatch):
    user = SimpleNamespace(id=1, selected_organization_id=42, is_superuser=False)
    key = "knowledge_base/42/11111111-1111-4111-8111-111111111111/example.txt"
    doc = SimpleNamespace(filename="example.txt", custom_metadata={"s3_key": key})
    lookup = AsyncMock(return_value=doc)
    sign = AsyncMock(return_value="https://storage.test/download")
    monkeypatch.setattr(s3_signed_url.db_client, "get_document_by_uuid", lookup)
    monkeypatch.setattr(s3_signed_url.storage_fs, "aget_signed_url", sign)
    context = SimpleNamespace(permissions=permissions_for_role("editor"))
    await s3_signed_url.get_signed_url(key, user=user, context=context)
    lookup.assert_awaited_once_with("11111111-1111-4111-8111-111111111111", 42)
    with pytest.raises(HTTPException) as exc:
        await s3_signed_url.get_signed_url(key + ".other", user=user, context=context)
    assert exc.value.status_code == 404
    lookup.return_value = None
    with pytest.raises(HTTPException) as exc:
        await s3_signed_url.get_signed_url(key, user=user, context=context)
    assert exc.value.status_code == 404
    sign.assert_awaited_once()
