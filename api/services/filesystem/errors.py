"""Storage diagnostics that omit URLs, credentials, and object contents."""

from traceback import walk_tb

from botocore.exceptions import ClientError
from minio.error import S3Error


def storage_error_details(exc: Exception) -> str:
    """Keep service error codes and frame locations without messages or locals."""
    kind = type(exc).__name__
    code = None
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code")
    elif isinstance(exc, S3Error):
        code = exc.code
    if isinstance(code, str) and code.isascii() and code.isalnum() and len(code) <= 64:
        kind = f"{kind} ({code})"
    if not exc.__traceback__:
        return kind
    frames = " -> ".join(
        f"{frame.f_code.co_name}:{lineno}"
        for frame, lineno in walk_tb(exc.__traceback__)
    )
    return f"{kind} at {frames}"
