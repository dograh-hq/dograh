"""Pulse (ConnectHub) telephony configuration schemas."""

from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

DEFAULT_AUTH_BASE_URL = "https://connecthub.pulsework360.com"
DEFAULT_CLICK_TO_CALL_URL = (
    "https://jxoclvto1l.execute-api.ap-south-1.amazonaws.com/v1/"
)
DEFAULT_CALL_LOG_URL = (
    "https://sb07coo11a.execute-api.ap-south-1.amazonaws.com/v1/websocketcallogfetch"
)


def _https_or_none(value: Optional[str]) -> Optional[str]:
    if value in (None, ""):
        return None
    value = value.strip()
    if not value.startswith("https://"):
        raise ValueError("Pulse API URLs must use https://")
    return value


class PulseConfigurationRequest(BaseModel):
    provider: Literal["pulse"] = Field(default="pulse")
    accountcode: str = Field(..., description="Pulse ConnectHub account code")
    membername: str = Field(..., description="Pulse ConnectHub member name")
    memberpassword: str = Field(..., description="Pulse ConnectHub member password")
    # Endpoint overrides. Pulse serves these from separate hosts (two are AWS
    # API Gateway stages), so they are configurable rather than derived.
    api_base_url: Optional[str] = Field(
        default=None,
        description=f"ConnectHub base URL (default {DEFAULT_AUTH_BASE_URL})",
    )
    click_to_call_url: Optional[str] = Field(
        default=None,
        description=f"Click-to-call endpoint (default {DEFAULT_CLICK_TO_CALL_URL})",
    )
    call_log_url: Optional[str] = Field(
        default=None,
        description=f"Call log fetch endpoint (default {DEFAULT_CALL_LOG_URL})",
    )
    # Phone numbers are owned by telephony_phone_numbers / factory attach.
    from_numbers: List[str] = Field(default_factory=list)

    @field_validator("api_base_url", "click_to_call_url", "call_log_url")
    @classmethod
    def _validate_url(cls, value: Optional[str]) -> Optional[str]:
        return _https_or_none(value)


class PulseConfigurationResponse(BaseModel):
    provider: Literal["pulse"] = Field(default="pulse")
    accountcode: str
    membername: str
    memberpassword: str  # masked on read
    api_base_url: Optional[str] = None
    click_to_call_url: Optional[str] = None
    call_log_url: Optional[str] = None
    from_numbers: List[str] = Field(default_factory=list)
