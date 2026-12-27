"""Storage uploads and browser policies using local endpoints and test credentials."""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aioboto3
import pytest
from aiohttp import web
from fastapi import HTTPException
from minio import Minio

from api.routes import knowledge_base, s3_signed_url, workflow, workflow_recording
from api.schemas.knowledge_base import DocumentUploadRequestSchema
from api.schemas.workflow_recording import BatchRecordingUploadRequestSchema
from api.services.direct_uploads import create_upload_form
from api.services.filesystem import MinioFileSystem, S3FileSystem

MIB = 1024 * 1024


async def _minio_for_put(aiohttp_server, put):
    app = web.Application()
    app.router.add_put("/bucket/{key:.*}", put)
    server = await aiohttp_server(app)
    storage = object.__new__(MinioFileSystem)
    storage.bucket_name = "bucket"
    storage.client = Minio(
        f"{server.host}:{server.port}",
        access_key="test",
        secret_key="test-secret",
        secure=False,
        region="us-east-1",
    )
    return storage


@pytest.mark.parametrize(
    "status,stored",
    [(200, True), (201, True), (204, True), (302, False), (403, False), (503, False)],
)
async def test_minio_upload_status(aiohttp_server, status, stored):
    requests = []

    async def put(request):
        requests.append((request.path, await request.read()))
        return web.Response(status=status)

    storage = await _minio_for_put(aiohttp_server, put)
    assert (
        await storage.acreate_file_from_bytes("run/notes #1+%.txt", b"text") is stored
    )
    assert requests == [("/bucket/run/notes #1+%.txt", b"text")]


async def test_cancelling_minio_upload_closes_the_in_flight_put(aiohttp_server):
    started = asyncio.Event()
    disconnected = asyncio.Event()
    release = asyncio.Event()

    async def put(request):
        await request.read()
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # The test server cancels a request handler on client disconnect.
            disconnected.set()
            raise
        return web.Response()

    storage = await _minio_for_put(aiohttp_server, put)
    upload = asyncio.create_task(
        storage.acreate_file_from_bytes("run/mixed.wav", b"audio")
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        upload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await upload
        await asyncio.wait_for(disconnected.wait(), 2)
    finally:
        release.set()
        await asyncio.gather(upload, return_exceptions=True)


async def test_s3_signs_browser_links_separately_from_worker_storage():
    storage = S3FileSystem(
        "test-bucket",
        endpoint_url="http://storage.local:9000",
        public_endpoint_url="https://files.example.com",
        signature_version="s3v4",
        addressing_style="path",
    )
    storage.session = aioboto3.Session(
        aws_access_key_id="test", aws_secret_access_key="test-secret"
    )
    key = "workflow-runs/7/42/mixed.wav"
    public = await storage.aget_signed_url(key)
    internal = await storage.aget_signed_url(key, use_internal_endpoint=True)
    assert public.startswith(f"https://files.example.com/test-bucket/{key}?")
    assert internal.startswith(f"http://storage.local:9000/test-bucket/{key}?")
    form = await storage.aget_presigned_post(
        file_path=key, content_type="audio/wav", max_size=1024, expiration=60
    )
    assert form["url"].rstrip("/") == "https://files.example.com/test-bucket"


@pytest.mark.parametrize("backend", ["s3", "minio"])
async def test_signed_policy_binds_literal_key_type_and_size(backend):
    # Use the real SDKs with explicit regions and dummy keys, so generating a
    # form never needs to contact an external bucket or metadata service.
    if backend == "s3":
        storage = S3FileSystem("test-bucket", signature_version="s3v4")
        storage.session = aioboto3.Session(
            aws_access_key_id="test",
            aws_secret_access_key="test-secret",
        )
    else:
        storage = object.__new__(MinioFileSystem)
        storage._bucket_ready = True
        storage.bucket_name = "test-bucket"
        storage.public_endpoint = "https://public.test"
        storage.client = Minio(
            "internal.test",
            access_key="test",
            secret_key="test-secret",
            region="us-east-1",
        )

    key = "recordings/7/greeting/hi #1?%20.wav"
    form = await create_upload_form(
        storage, organization_id=7, key=key, content_type="audio/wav", file_size=1234
    )
    assert form.expires_in == 1800
    if backend == "minio":
        assert form.upload_url == "https://public.test/test-bucket/"
    fields = form.upload_fields
    assert fields["key"] == key
    assert fields["Content-Type"] == "audio/wav"
    assert fields["x-amz-signature"]
    conditions = json.loads(base64.b64decode(fields["policy"]))["conditions"]
    assert ["content-length-range", 1, 1234] in conditions
    for name, value in (
        ("key", key),
        ("Content-Type", "audio/wav"),
        ("bucket", "test-bucket"),
    ):
        assert {name: value} in conditions or ["eq", "$" + name, value] in conditions


async def test_all_upload_routes_apply_their_own_limits(monkeypatch):
    user = SimpleNamespace(id=1, selected_organization_id=7)
    sign = AsyncMock(
        return_value={"url": "https://storage.test/", "fields": {"policy": "signed"}}
    )
    for module in (knowledge_base, workflow_recording, workflow, s3_signed_url):
        monkeypatch.setattr(
            module, "storage_fs", SimpleNamespace(aget_presigned_post=sign)
        )
    monkeypatch.setattr(
        workflow.db_client, "get_workflow", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(
        workflow_recording,
        "_generate_unique_recording_id",
        AsyncMock(side_effect=["clip1", "clip2"]),
    )

    doc = await knowledge_base.get_upload_url(
        DocumentUploadRequestSchema(filename="guide.pdf", mime_type="application/pdf"),
        user,
    )
    batch = await workflow_recording.get_upload_urls(
        BatchRecordingUploadRequestSchema(
            files=[
                {"filename": "one.wav", "file_size": 5 * MIB},
                {"filename": "two.wav", "file_size": 17},
            ]
        ),
        user,
    )
    csv = await s3_signed_url.get_presigned_upload_url(
        s3_signed_url.PresignedUploadUrlRequest(
            file_name="list.csv", file_size=10 * MIB
        ),
        user,
    )
    ambient = await workflow.get_ambient_noise_upload_url(
        workflow.AmbientNoiseUploadRequest(
            workflow_id=4, filename="noise.wav", file_size=10 * MIB
        ),
        user,
    )
    cases = [
        (doc, doc.s3_key, "knowledge_base/7/", 5 * MIB, 1800, "application/pdf"),
        (
            batch.items[0],
            batch.items[0].storage_key,
            "recordings/7/clip1/",
            5 * MIB,
            1800,
            "audio/wav",
        ),
        (
            batch.items[1],
            batch.items[1].storage_key,
            "recordings/7/clip2/",
            17,
            1800,
            "audio/wav",
        ),
        (csv, csv.file_key, "campaigns/7/", 10 * MIB, 900, "text/csv"),
        (
            ambient,
            ambient.storage_key,
            "ambient-noise/7/4/",
            10 * MIB,
            1800,
            "audio/wav",
        ),
    ]
    for call, (form, key, prefix, limit, expiration, media) in zip(
        sign.await_args_list, cases, strict=True
    ):
        assert key.startswith(prefix)
        assert form.upload_fields == {"policy": "signed"}
        assert form.expires_in == expiration
        assert call.kwargs == dict(
            file_path=key, content_type=media, max_size=limit, expiration=expiration
        )


@pytest.mark.parametrize(
    "key,size",
    [
        ("knowledge_base/7/id/name", 5 * MIB + 1),
        ("recordings/7/song/name", 5 * MIB + 1),
        ("campaigns/7/list.csv", 10 * MIB + 1),
        ("ambient-noise/7/1/song", 10 * MIB + 1),
        ("campaigns/7/list.csv", 0),
        ("recordings/8/song/name", 4),
        ("workflow-runs/7/1/user.wav", 4),
        ("knowledge_base/7/id/${filename}", None),
    ],
)
async def test_invalid_target_or_size_never_reaches_storage(key, size):
    storage = SimpleNamespace(aget_presigned_post=AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await create_upload_form(
            storage,
            organization_id=7,
            key=key,
            content_type="text/plain",
            file_size=size,
        )
    assert exc.value.status_code == 400
    storage.aget_presigned_post.assert_not_awaited()


async def test_signing_failure_is_generic_and_never_returns_unsigned_url():
    storage = SimpleNamespace(
        aget_presigned_post=AsyncMock(side_effect=RuntimeError("private credential"))
    )
    with pytest.raises(HTTPException) as exc:
        await create_upload_form(
            storage,
            organization_id=7,
            key="campaigns/7/list.csv",
            content_type="text/csv",
        )
    assert exc.value.status_code == 500
    assert "private" not in exc.value.detail


@pytest.mark.parametrize("bucket", ["new", "legacy", "custom"])
def test_minio_only_configures_read_access_on_managed_buckets(monkeypatch, bucket):
    client = Mock()
    client.bucket_exists.return_value = bucket != "new"
    legacy = [
        {
            "Effect": "Allow",
            "Principal": {"AWS": ["*"]},
            "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
            "Resource": ["arn:aws:s3:::bucket/*"],
        },
        {
            "Effect": "Allow",
            "Principal": {"AWS": ["*"]},
            "Action": ["s3:ListBucket"],
            "Resource": ["arn:aws:s3:::bucket"],
        },
    ]
    if bucket == "custom":
        legacy[0]["Condition"] = {"Bool": {"aws:SecureTransport": "true"}}
    client.get_bucket_policy.return_value = json.dumps({"Statement": legacy})
    monkeypatch.setattr(
        "api.services.filesystem.minio.Minio", Mock(return_value=client)
    )
    MinioFileSystem(bucket_name="bucket", public_endpoint="https://public.test")
    if bucket == "custom":
        client.set_bucket_policy.assert_not_called()
    else:
        client.set_bucket_policy.assert_called_once()
        policy = json.loads(client.set_bucket_policy.call_args.args[1])
        assert [s["Action"] for s in policy["Statement"]] == [["s3:GetObject"]]


async def test_minio_retries_failed_bucket_setup_before_signing(monkeypatch):
    client = Mock()
    client.bucket_exists.side_effect = OSError("unavailable")
    monkeypatch.setattr(
        "api.services.filesystem.minio.Minio", Mock(return_value=client)
    )
    storage = MinioFileSystem(
        bucket_name="bucket", public_endpoint="https://public.test"
    )
    with pytest.raises(HTTPException) as exc:
        await create_upload_form(
            storage,
            organization_id=7,
            key="campaigns/7/list.csv",
            content_type="text/csv",
        )
    assert exc.value.status_code == 500
    assert client.bucket_exists.call_count == 2
    client.presigned_post_policy.assert_not_called()


@pytest.mark.parametrize(
    "principal,actions,blocked",
    [
        ("*", "s3:PutObject", True),
        ({"AWS": ["*"]}, ["s3:GetObject", "s3:Put*"], True),
        ({"AWS": "*"}, "s3:*", True),
        ("*", "*", True),
        ("*", "s3:GetObject", False),
        ({"AWS": ["arn:aws:iam::123456789012:user/uploader"]}, "s3:PutObject", False),
    ],
)
async def test_custom_policies_are_never_overwritten(
    monkeypatch, principal, actions, blocked
):
    client = Mock()
    client.bucket_exists.return_value = True
    client.get_bucket_policy.return_value = json.dumps(
        {
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": principal,
                    "Action": actions,
                    "Resource": ["arn:aws:s3:::bucket/*"],
                    "Condition": {"Bool": {"aws:SecureTransport": "true"}},
                }
            ]
        }
    )
    client.presigned_post_policy.return_value = {"policy": "signed"}
    monkeypatch.setattr(
        "api.services.filesystem.minio.Minio", Mock(return_value=client)
    )
    storage = MinioFileSystem(
        bucket_name="bucket", public_endpoint="https://public.test"
    )
    request = create_upload_form(
        storage, organization_id=7, key="campaigns/7/list.csv", content_type="text/csv"
    )
    if blocked:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == 500
        client.presigned_post_policy.assert_not_called()
    else:
        assert (await request).upload_fields["policy"] == "signed"
    client.set_bucket_policy.assert_not_called()
