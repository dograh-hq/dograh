"""Customer-safe model failures carried through the builder event stream."""

import httpx
from fastapi import HTTPException

from api.constants import DEPLOYMENT_MODE
from api.errors.failure import (
    DograhFailure,
    ErrorSource,
    classify_exception,
    classify_http_response,
)
from api.errors.mps import MPS_UNAVAILABLE_PUBLIC_MESSAGE


def classify_builder_failure(exc: Exception) -> DograhFailure:
    # MPS quota checks can return 403. Only the structured billing reason
    # identifies an empty balance. Never infer it from provider prose.
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 403:
        try:
            body = exc.response.json()
        except (ValueError, httpx.ResponseNotRead):
            body = None
        match body:
            case {"detail": {"error": "insufficient_credits"}}:
                return classify_http_response(
                    402,
                    "Insufficient Dograh credits",
                    source=ErrorSource.LLM,
                    provider="dograh",
                    provider_error_code="insufficient_credits",
                    context={"upstream_status_code": 403},
                )
    return classify_exception(exc, source=ErrorSource.LLM, provider="dograh")


class BuilderModelError(HTTPException):
    def __init__(
        self, failure: DograhFailure, *, upstream_status_code: int | None = None
    ) -> None:
        status_code = 503
        message = MPS_UNAVAILABLE_PUBLIC_MESSAGE
        if failure.code == "dograh-timeout" or upstream_status_code in {408, 504}:
            status_code = 504
        elif failure.code == "dograh-insufficient-credits":
            status_code = 402
            # A self-hosted builder runs on the Dograh key in the model
            # configuration, which need not belong to the connected account
            # the Billing page tops up. Name the key's account, not that one.
            account = (
                "The Dograh account of the key your models use"
                if DEPLOYMENT_MODE == "oss"
                else "This workspace"
            )
            message = f"{account} needs more credits to use the workflow builder. " + (
                "Add credits to that account to continue."
                if DEPLOYMENT_MODE == "oss"
                else "Add credits on the Billing page to continue."
            )
        elif upstream_status_code in {401, 403}:
            status_code = upstream_status_code
            message = "Dograh no longer accepts this organization's Dograh key. " + (
                "Reconnect your Dograh account on the Models page, then try again."
                if DEPLOYMENT_MODE == "oss"
                else "Check the Dograh connection on the Models page, then try again."
            )
        elif upstream_status_code == 429:
            status_code = 429
            message = "Dograh's model service (MPS) is rate limiting requests. Try again later."
        elif upstream_status_code is not None and 400 <= upstream_status_code < 500:
            status_code = upstream_status_code
            message = (
                "Dograh's model service (MPS) rejected the builder request "
                f"(HTTP {upstream_status_code})."
            )
        super().__init__(status_code=status_code, detail=message)
        self.error_code = failure.code
        self.retryable = failure.retryable
        self.upstream_status_code = upstream_status_code

    def event(self) -> dict:
        return {
            "type": "error",
            "message": self.detail,
            "status_code": self.status_code,
            "error_code": self.error_code,
            "retryable": self.retryable,
            "upstream_status_code": self.upstream_status_code,
        }
