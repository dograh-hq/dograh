"""Errors raised at the Model Proxy Service boundary."""

MPS_UNAVAILABLE_PUBLIC_MESSAGE = (
    "A Dograh service is temporarily unavailable. Please try again later."
)


class MPSUnavailableError(ConnectionError):
    """MPS could not complete an operation for a Dograh-owned reason.

    ``status_code`` is retained as structured classifier input. Response bodies are
    deliberately excluded because upstream payloads may contain sensitive details.
    """

    def __init__(self, operation: str, *, status_code: int | None = None) -> None:
        self.operation = operation
        self.status_code = status_code
        detail = f"MPS could not complete {operation}"
        if status_code is not None:
            detail = f"{detail} (HTTP {status_code})"
        super().__init__(detail)


class MPSRequestRejectedError(Exception):
    """MPS refused a customer's request for a reason the customer can act on.

    Raised for MPS's customer-facing refusals (not enough credits, a number
    that is no longer available, a limit reached). ``message`` is written by
    MPS for the customer and is safe to show; ``code`` is its stable reason.
    Dograh-owned failures (auth, outages) raise ``MPSUnavailableError`` instead.
    """

    def __init__(self, operation: str, *, status_code: int, code: str, message: str):
        self.operation = operation
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(f"MPS refused {operation} ({status_code} {code}): {message}")
