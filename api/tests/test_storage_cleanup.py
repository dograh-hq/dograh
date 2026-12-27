"""Storage backends must stream all pages and delete only the specified key."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from api.services.filesystem import MinioFileSystem, S3FileSystem


async def test_minio_iterates_multiple_batches_and_deletes_one_object():
    storage = object.__new__(MinioFileSystem)
    storage.bucket_name = "test-bucket"
    storage.client = MagicMock()
    modified = datetime.now(UTC)
    keys = [f"share-logos/1/2/{i}.png" for i in range(501)]
    storage.client.list_objects.return_value = (
        SimpleNamespace(object_name=key, last_modified=modified) for key in keys
    )
    assert [item async for item in storage.aiter_files("share-logos/")] == [
        (key, modified) for key in keys
    ]
    storage.client.list_objects.assert_called_once_with(
        "test-bucket", prefix="share-logos/", recursive=True
    )
    await storage.adelete_file(keys[0])
    storage.client.remove_object.assert_called_once_with("test-bucket", keys[0])


async def test_s3_iterates_multiple_pages_and_deletes_one_object():
    storage = S3FileSystem("test-bucket")
    storage.session = MagicMock()
    client = storage.session.client.return_value.__aenter__.return_value
    client.get_paginator = MagicMock()
    client.delete_object = AsyncMock()
    paginate = client.get_paginator.return_value.paginate
    modified = datetime.now(UTC)
    keys = ["share-logos/1/2/one.png", "share-logos/1/2/two.png"]
    paginate.return_value.__aiter__.return_value = [
        {"Contents": [{"Key": key, "LastModified": modified}]} for key in keys
    ]
    assert [item async for item in storage.aiter_files("share-logos/")] == [
        (key, modified) for key in keys
    ]
    client.get_paginator.assert_called_once_with("list_objects_v2")
    paginate.assert_called_once_with(Bucket="test-bucket", Prefix="share-logos/")
    await storage.adelete_file(keys[0])
    client.delete_object.assert_awaited_once_with(Bucket="test-bucket", Key=keys[0])
