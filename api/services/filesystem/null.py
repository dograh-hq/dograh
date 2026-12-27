from typing import Any, Dict, NoReturn, Optional

from .base import AsyncReadable, BaseFileSystem, PresignedPost


class NullFileSystem(BaseFileSystem):
    """No-op filesystem used when storage is not configured (e.g. tests).

    Every operation raises so that any test that exercises storage fails
    loudly instead of silently succeeding against a stub.
    """

    def _fail(self, op: str) -> NoReturn:
        raise RuntimeError(
            f"NullFileSystem.{op} called — storage is not configured. "
            "Set ENVIRONMENT to a non-test value or inject a real filesystem fixture."
        )

    async def acreate_file(self, file_path: str, content: AsyncReadable) -> bool:
        self._fail("acreate_file")

    async def aupload_file(self, local_path: str, destination_path: str) -> bool:
        self._fail("aupload_file")

    async def aget_signed_url(
        self,
        file_path: str,
        expiration: int = 3600,
        force_inline: bool = False,
        use_internal_endpoint: bool = False,
    ) -> Optional[str]:
        self._fail("aget_signed_url")

    async def aget_file_metadata(self, file_path: str) -> Optional[Dict[str, Any]]:
        self._fail("aget_file_metadata")

    async def aget_presigned_post(
        self, *, file_path: str, content_type: str, max_size: int, expiration: int
    ) -> PresignedPost:
        self._fail("aget_presigned_post")

    async def adownload_file(self, source_path: str, local_path: str) -> bool:
        self._fail("adownload_file")

    async def acopy_file(self, source_path: str, destination_path: str) -> bool:
        self._fail("acopy_file")

    def aiter_files(self, prefix: str) -> NoReturn:
        self._fail("aiter_files")

    async def adelete_file(self, file_path: str) -> None:
        self._fail("adelete_file")
