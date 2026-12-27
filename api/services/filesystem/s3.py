from typing import Any, Dict, Optional

import aioboto3
from botocore.config import Config
from botocore.exceptions import ClientError
from loguru import logger

from .base import AsyncReadable, BaseFileSystem, PresignedPost
from .errors import storage_error_details


class S3FileSystem(BaseFileSystem):
    """S3 implementation of the filesystem interface."""

    def __init__(
        self,
        bucket_name: str,
        region_name: str = "us-east-1",
        endpoint_url: Optional[str] = None,
        signature_version: Optional[str] = None,
        addressing_style: Optional[str] = None,
        public_endpoint_url: str | None = None,
    ):
        """Initialize S3 filesystem.

        Args:
            bucket_name: Name of the S3 bucket
            region_name: AWS region name
            endpoint_url: Optional custom S3 endpoint (e.g. for MinIO/rustfs).
                ``None`` uses AWS's default endpoint resolution.
            signature_version: Optional botocore signature version (e.g.
                ``"s3v4"``). ``None`` keeps botocore's default signing behavior.
            addressing_style: Optional S3 addressing style (``"path"`` /
                ``"virtual"`` / ``"auto"``). ``None`` keeps botocore's default.
            public_endpoint_url: Optional browser-facing endpoint for signing
                download URLs and upload forms. Defaults to the storage endpoint.
        """
        self.bucket_name = bucket_name
        self.region_name = region_name
        self.endpoint_url = endpoint_url
        self.public_endpoint_url = public_endpoint_url or endpoint_url
        self.session = aioboto3.Session()

        # Build a botocore Config only when an override is requested so that the
        # default behavior is byte-for-byte unchanged when no env vars are set.
        config_kwargs: Dict[str, Any] = {}
        if signature_version:
            config_kwargs["signature_version"] = signature_version
        if addressing_style:
            config_kwargs["s3"] = {"addressing_style": addressing_style}
        self._config = Config(**config_kwargs) if config_kwargs else None

    def _client_kwargs(self, *, public: bool = False) -> dict[str, Any]:
        """Common kwargs for every ``session.client("s3", ...)`` call.

        Only includes ``endpoint_url`` / ``config`` when configured, so default
        deployments behave exactly as before.
        """
        kwargs: Dict[str, Any] = {"region_name": self.region_name}
        endpoint = self.public_endpoint_url if public else self.endpoint_url
        if endpoint:
            kwargs["endpoint_url"] = endpoint
        if self._config is not None:
            kwargs["config"] = self._config
        return kwargs

    async def acreate_file(self, file_path: str, content: AsyncReadable) -> bool:
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                await s3_client.put_object(
                    Bucket=self.bucket_name, Key=file_path, Body=await content.read()
                )
            return True
        except ClientError:
            return False

    async def aupload_file(self, local_path: str, destination_path: str) -> bool:
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                await s3_client.upload_file(
                    local_path, self.bucket_name, destination_path
                )
            return True
        except ClientError:
            return False

    async def aget_signed_url(
        self,
        file_path: str,
        expiration: int = 3600,
        force_inline: bool = False,
        use_internal_endpoint: bool = False,
    ) -> Optional[str]:
        """Generate a presigned GET url for the given object.

        For transcript text files we force the response headers so that the
        browser renders the content **inline** instead of triggering a file
        download.  We do this by asking S3 to override the content type &
        disposition on the response.
        """
        try:
            # SigV4 includes the host, so sign against the destination directly.
            kwargs = self._client_kwargs(public=not use_internal_endpoint)
            async with self.session.client("s3", **kwargs) as s3_client:
                params = {"Bucket": self.bucket_name, "Key": file_path}

                # Make artifacts viewable inline in the browser when requested
                if force_inline:
                    if file_path.endswith(".txt"):
                        params.update(
                            {
                                "ResponseContentType": "text/plain",
                                "ResponseContentDisposition": "inline",
                            }
                        )
                    elif file_path.endswith(".wav"):
                        params.update(
                            {
                                "ResponseContentType": "audio/wav",
                                "ResponseContentDisposition": "inline",
                            }
                        )
                    elif file_path.endswith(".mp3"):
                        params.update(
                            {
                                "ResponseContentType": "audio/mpeg",
                                "ResponseContentDisposition": "inline",
                            }
                        )

                url = await s3_client.generate_presigned_url(
                    "get_object",
                    Params=params,
                    ExpiresIn=expiration,
                )
            return url
        except ClientError as exc:
            logger.error("S3 URL signing failed ({})", storage_error_details(exc))
            return None

    async def aget_file_metadata(self, file_path: str) -> Optional[Dict[str, Any]]:
        """Get S3 object metadata."""
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                response = await s3_client.head_object(
                    Bucket=self.bucket_name, Key=file_path
                )
                return {
                    "size": response.get("ContentLength"),
                    "created_at": response.get("LastModified"),
                    "modified_at": response.get("LastModified"),
                    "etag": response.get("ETag", "").strip('"'),
                    "content_type": response.get("ContentType"),
                    "storage_class": response.get("StorageClass"),
                }
        except ClientError:
            return None

    async def aget_presigned_post(
        self, *, file_path: str, content_type: str, max_size: int, expiration: int
    ) -> PresignedPost:
        async with self.session.client(
            "s3", **self._client_kwargs(public=True)
        ) as s3_client:
            return await s3_client.generate_presigned_post(
                Bucket=self.bucket_name,
                Key=file_path,
                Fields={"Content-Type": content_type},
                Conditions=[
                    {"Content-Type": content_type},
                    ["content-length-range", 1, max_size],
                ],
                ExpiresIn=expiration,
            )

    async def adownload_file(self, source_path: str, local_path: str) -> bool:
        """Download a file from S3 to local path."""
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                await s3_client.download_file(self.bucket_name, source_path, local_path)
            return True
        except ClientError as exc:
            logger.error("S3 download failed ({})", storage_error_details(exc))
            return False

    async def acopy_file(self, source_path: str, destination_path: str) -> bool:
        """Copy a file within S3 (server-side copy)."""
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                await s3_client.copy_object(
                    Bucket=self.bucket_name,
                    Key=destination_path,
                    CopySource={"Bucket": self.bucket_name, "Key": source_path},
                )
            return True
        except ClientError:
            return False

    async def aiter_files(self, prefix: str):
        async with self.session.client("s3", **self._client_kwargs()) as client:
            pages = client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket_name, Prefix=prefix
            )
            async for page in pages:
                for obj in page.get("Contents", []):
                    yield obj["Key"], obj["LastModified"]

    async def adelete_file(self, file_path: str) -> None:
        async with self.session.client("s3", **self._client_kwargs()) as client:
            await client.delete_object(Bucket=self.bucket_name, Key=file_path)
