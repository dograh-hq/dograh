import asyncio
import json
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from itertools import islice
from typing import Any, Dict, Optional
from urllib.parse import quote

import aiohttp
from loguru import logger
from minio import Minio
from minio.datatypes import PostPolicy
from minio.error import S3Error
from yarl import URL

from .base import AsyncReadable, BaseFileSystem, PresignedPost
from .errors import storage_error_details


def _legacy_public_policy(policy: dict, resource: str) -> bool:
    statements = policy.get("Statement", [])
    if not isinstance(statements, list) or len(statements) != 2:
        return False
    expected = {
        resource: {"s3:ListBucket"},
        f"{resource}/*": {"s3:GetObject", "s3:PutObject", "s3:DeleteObject"},
    }
    for statement in statements:
        if (
            set(statement) != {"Effect", "Principal", "Action", "Resource"}
            or statement["Effect"] != "Allow"
            or statement["Principal"] not in ({"AWS": "*"}, {"AWS": ["*"]})
            or len(statement["Resource"]) != 1
            or expected.pop(statement["Resource"][0], None) != set(statement["Action"])
        ):
            return False
    return not expected


def _may_allow_anonymous_writes(policy: dict) -> bool:
    """Reject potentially public writes, including conditional or wildcard grants.

    This deliberately does not try to evaluate IAM conditions or prove that
    another statement cancels a grant. Custom policies stay operator-managed.
    """
    statements = policy["Statement"]
    if isinstance(statements, dict):
        statements = [statements]
    for statement in statements:
        if statement["Effect"] != "Allow":
            continue
        principal = statement.get("Principal", "*")
        if isinstance(principal, dict):
            principal = principal.get("AWS", [])
        if isinstance(principal, str):
            principal = [principal]
        if "*" not in principal:
            continue
        actions = statement.get("Action", "*")
        if isinstance(actions, str):
            actions = [actions]
        if any(fnmatchcase("s3:putobject", action.lower()) for action in actions):
            return True
    return False


class MinioFileSystem(BaseFileSystem):
    """MinIO implementation of the filesystem interface for OSS users.

    Two endpoints, two different purposes:
    - endpoint (host:port) + secure (bool): used by the MinIO SDK for
      container-to-container calls. The SDK requires these split.
    - public_endpoint (full URL, e.g. "https://example.com"): used verbatim
      when building URLs that browsers will fetch. Required.
    """

    def __init__(
        self,
        endpoint: str = "localhost:9000",
        access_key: str = "minioadmin",
        secret_key: str = "minioadmin",
        bucket_name: str = "voice-audio",
        secure: bool = False,
        public_endpoint: Optional[str] = None,
    ):
        if not public_endpoint:
            raise ValueError(
                "MinioFileSystem requires public_endpoint (set MINIO_PUBLIC_ENDPOINT). "
                "Expected a full URL with scheme, e.g. 'http://localhost:9000' or 'https://example.com'."
            )
        if not (
            public_endpoint.startswith("http://")
            or public_endpoint.startswith("https://")
        ):
            raise ValueError(
                f"MINIO_PUBLIC_ENDPOINT must include a scheme (http:// or https://), got: {public_endpoint!r}"
            )

        self.bucket_name = bucket_name
        self.endpoint = endpoint
        self.public_endpoint = public_endpoint.rstrip("/")
        self.secure = secure
        self.access_key = access_key
        self.secret_key = secret_key

        # Client for internal operations (uploads, etc.)
        self.client = Minio(
            endpoint, access_key=access_key, secret_key=secret_key, secure=secure
        )

        self._bucket_ready = False
        try:
            self._configure_bucket()
            self._bucket_ready = True
        except Exception as exc:
            # Some deployments use an externally managed bucket. Never
            # fall back to an unsigned upload when setup fails.
            logger.warning(
                "MinIO bucket setup failed. Check that anonymous writes are disabled ({})",
                storage_error_details(exc),
            )

    def _configure_bucket(self) -> None:
        resource = f"arn:aws:s3:::{self.bucket_name}"
        if self.client.bucket_exists(self.bucket_name):
            try:
                current = json.loads(self.client.get_bucket_policy(self.bucket_name))
            except S3Error as exc:
                if exc.code == "NoSuchBucketPolicy":
                    return  # Never add public access to a private bucket.
                raise
            # Only migrate the exact policy installed by older Dograh versions.
            # Leave operator-managed policies and conditional grants intact.
            if not _legacy_public_policy(current, resource):
                if _may_allow_anonymous_writes(current):
                    raise RuntimeError("Unsafe anonymous MinIO write grant")
                return
        else:
            self.client.make_bucket(self.bucket_name)

        # Existing MinIO downloads use public object URLs. Writes use signed
        # POST exclusively. Listing and deleting require credentials.
        self.client.set_bucket_policy(
            self.bucket_name,
            json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {"AWS": ["*"]},
                            "Action": ["s3:GetObject"],
                            "Resource": [f"{resource}/*"],
                        }
                    ],
                }
            ),
        )

    async def acreate_file(self, file_path: str, content: AsyncReadable) -> bool:
        try:
            data = await content.read()
            # Only signing (which can look up the bucket region) runs in a
            # thread. Keep the PUT on the event loop so an artifact timeout
            # closes the connection instead of leaving a background writer.
            signed_url = await asyncio.to_thread(
                self.client.presigned_put_object,
                self.bucket_name,
                file_path,
                expires=timedelta(minutes=5),
            )
            async with (
                aiohttp.ClientSession() as session,
                session.put(
                    URL(signed_url, encoded=True), data=data, allow_redirects=False
                ) as response,
            ):
                return 200 <= response.status < 300
        except (S3Error, aiohttp.ClientError) as exc:
            logger.error("MinIO upload failed ({})", storage_error_details(exc))
            return False

    async def aupload_file(self, local_path: str, destination_path: str) -> bool:
        try:

            def _fput():
                self.client.fput_object(self.bucket_name, destination_path, local_path)

            await asyncio.to_thread(_fput)
            return True
        except S3Error:
            return False

    async def aget_signed_url(
        self,
        file_path: str,
        expiration: int = 3600,
        force_inline: bool = False,
        use_internal_endpoint: bool = False,
    ) -> Optional[str]:
        try:
            if use_internal_endpoint:
                protocol = "https" if self.secure else "http"
                base = f"{protocol}://{self.endpoint}"
            else:
                base = self.public_endpoint
            return f"{base}/{self.bucket_name}/{quote(file_path)}"
        except Exception as exc:
            logger.error("MinIO URL signing failed ({})", storage_error_details(exc))
            return None

    async def aget_file_metadata(self, file_path: str) -> Optional[Dict[str, Any]]:
        """Get MinIO object metadata."""
        try:

            def _stat():
                return self.client.stat_object(self.bucket_name, file_path)

            stat = await asyncio.to_thread(_stat)
            return {
                "size": stat.size,
                "created_at": stat.last_modified,
                "modified_at": stat.last_modified,
                "etag": stat.etag.strip('"') if stat.etag else None,
                "content_type": stat.content_type,
                "storage_class": None,  # MinIO doesn't have storage classes like S3
            }
        except S3Error:
            return None

    async def aget_presigned_post(
        self, *, file_path: str, content_type: str, max_size: int, expiration: int
    ) -> PresignedPost:
        # Setup can race other workers during startup. Retry before signing,
        # so a failed migration of a legacy public-write policy is visible.
        if not self._bucket_ready:
            await asyncio.to_thread(self._configure_bucket)
            self._bucket_ready = True
        policy = PostPolicy(
            self.bucket_name, datetime.now(UTC) + timedelta(seconds=expiration)
        )
        policy.add_equals_condition("key", file_path)
        policy.add_equals_condition("Content-Type", content_type)
        policy.add_content_length_range_condition(1, max_size)
        fields = await asyncio.to_thread(self.client.presigned_post_policy, policy)
        # The MinIO SDK returns only signature fields. The browser must
        # submit the two exact-match fields as well, to the public endpoint.
        return {
            "url": f"{self.public_endpoint}/{self.bucket_name}/",
            "fields": {**fields, "key": file_path, "Content-Type": content_type},
        }

    async def adownload_file(self, source_path: str, local_path: str) -> bool:
        """Download a file from MinIO to local path."""
        try:

            def _fget():
                self.client.fget_object(self.bucket_name, source_path, local_path)

            await asyncio.to_thread(_fget)
            return True
        except S3Error as exc:
            logger.error("MinIO download failed ({})", storage_error_details(exc))
            return False

    async def acopy_file(self, source_path: str, destination_path: str) -> bool:
        """Copy a file within MinIO (server-side copy)."""
        try:
            from minio.commonconfig import CopySource

            def _copy():
                self.client.copy_object(
                    self.bucket_name,
                    destination_path,
                    CopySource(self.bucket_name, source_path),
                )

            await asyncio.to_thread(_copy)
            return True
        except S3Error:
            return False

    async def aiter_files(self, prefix: str):
        # The sync SDK fetches pages lazily as the iterator advances.
        objects = iter(
            self.client.list_objects(self.bucket_name, prefix=prefix, recursive=True)
        )
        while batch := await asyncio.to_thread(list, islice(objects, 500)):
            for obj in batch:
                yield obj.object_name, obj.last_modified

    async def adelete_file(self, file_path: str) -> None:
        await asyncio.to_thread(self.client.remove_object, self.bucket_name, file_path)
