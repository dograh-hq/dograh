"""HTTP client for the Pulse ConnectHub API.

Endpoints (from the ConnectHub API documentation v1.0):

* ``POST {api_base_url}/auth/token`` — accountcode/membername/memberpassword
  → non-expiring bearer token.
* ``POST {click_to_call_url}`` — places an outbound call and streams it to
  ``ws_url``.
* ``POST {api_base_url}/telephony/clinumber/map/callflow/integration`` — binds
  an inbound CLI number to a fixed websocket URL.
* ``POST {call_log_url}`` — call record by ``unique_call_identifier``,
  retained for one hour.

Pulse expects bare 10-digit national numbers (it rejects ``91…``, ``+91…``
and ``0…`` forms), see :func:`to_pulse_number`.
"""

import asyncio
from typing import Any, Dict, Optional, Tuple

import aiohttp
from loguru import logger

from api.enums import TelephonyCallStatus

from .config import (
    DEFAULT_AUTH_BASE_URL,
    DEFAULT_CALL_LOG_URL,
    DEFAULT_CLICK_TO_CALL_URL,
)

_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20)

# Token cache shared across provider instances in this process. Pulse tokens
# do not expire, so a token is only refreshed after an auth rejection.
_TOKEN_CACHE: Dict[Tuple[str, str, str, str], str] = {}
_TOKEN_LOCKS: Dict[Tuple[str, str, str, str], asyncio.Lock] = {}

_DISPOSITION_TO_STATUS = {
    "ANSWERED": TelephonyCallStatus.COMPLETED,
    "COMPLETED": TelephonyCallStatus.COMPLETED,
    "NO ANSWER": TelephonyCallStatus.NO_ANSWER,
    "NOANSWER": TelephonyCallStatus.NO_ANSWER,
    "NO_ANSWER": TelephonyCallStatus.NO_ANSWER,
    "NOT ANSWERED": TelephonyCallStatus.NO_ANSWER,
    "BUSY": TelephonyCallStatus.BUSY,
    "FAILED": TelephonyCallStatus.FAILED,
    "CONGESTION": TelephonyCallStatus.FAILED,
    "CHANUNAVAIL": TelephonyCallStatus.FAILED,
    "CANCEL": TelephonyCallStatus.CANCELED,
    "CANCELED": TelephonyCallStatus.CANCELED,
    "CANCELLED": TelephonyCallStatus.CANCELED,
}


class PulseAPIError(Exception):
    """A Pulse API call failed. ``status_code`` is None for transport errors."""

    def __init__(self, message: str, *, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def to_pulse_number(number: str) -> str:
    """Convert an E.164 / national Indian number to Pulse's 10-digit form."""
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[1:]
    return digits


def disposition_to_status(disposition: Optional[str]) -> Optional[TelephonyCallStatus]:
    if not disposition:
        return None
    return _DISPOSITION_TO_STATUS.get(str(disposition).strip().upper())


class PulseClient:
    def __init__(
        self,
        *,
        accountcode: str,
        membername: str,
        memberpassword: str,
        api_base_url: Optional[str] = None,
        click_to_call_url: Optional[str] = None,
        call_log_url: Optional[str] = None,
    ):
        self.accountcode = accountcode
        self.membername = membername
        self.memberpassword = memberpassword
        self.api_base_url = (api_base_url or DEFAULT_AUTH_BASE_URL).rstrip("/")
        self.click_to_call_url = click_to_call_url or DEFAULT_CLICK_TO_CALL_URL
        self.call_log_url = call_log_url or DEFAULT_CALL_LOG_URL

    @property
    def _cache_key(self) -> Tuple[str, str, str, str]:
        return (
            self.api_base_url,
            self.accountcode,
            self.membername,
            self.memberpassword,
        )

    async def fetch_token(self) -> str:
        """Authenticate and return a fresh token (bypasses the cache)."""
        body = {
            "accountcode": self.accountcode,
            "membername": self.membername,
            "memberpassword": self.memberpassword,
        }
        status, data = await self._post_json(f"{self.api_base_url}/auth/token", body)
        token = data.get("token") if isinstance(data, dict) else None
        if status != 200 or not token:
            message = data.get("message") if isinstance(data, dict) else data
            raise PulseAPIError(
                f"Pulse authentication failed (HTTP {status}): {message}",
                status_code=status,
            )
        return str(token)

    async def get_token(self, *, refresh: bool = False) -> str:
        key = self._cache_key
        if not refresh and key in _TOKEN_CACHE:
            return _TOKEN_CACHE[key]
        lock = _TOKEN_LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            if not refresh and key in _TOKEN_CACHE:
                return _TOKEN_CACHE[key]
            token = await self.fetch_token()
            _TOKEN_CACHE[key] = token
            return token

    async def _post_json(
        self, url: str, body: Dict[str, Any], token: Optional[str] = None
    ) -> Tuple[int, Any]:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session:
                async with session.post(url, json=body, headers=headers) as response:
                    try:
                        data = await response.json(content_type=None)
                    except Exception:
                        data = {"raw": await response.text()}
                    return response.status, data
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise PulseAPIError(f"Pulse request to {url} failed: {e}") from e

    async def _authed_post(self, url: str, body: Dict[str, Any]) -> Tuple[int, Any]:
        """POST with the cached token, refreshing once on an auth rejection."""
        token = await self.get_token()
        status, data = await self._post_json(url, body, token)
        if status in (401, 403):
            logger.info("Pulse token rejected; re-authenticating")
            token = await self.get_token(refresh=True)
            status, data = await self._post_json(url, body, token)
        return status, data

    async def click_to_call(
        self,
        *,
        ws_url: str,
        agent_phone_number: str,
        user_phone_number: str,
        unique_call_identifier: str,
        custom_parameters: Dict[str, Any],
    ) -> Dict[str, Any]:
        body = {
            "ws_url": ws_url,
            "agent_phone_number": to_pulse_number(agent_phone_number),
            "user_phone_number": to_pulse_number(user_phone_number),
            "unique_call_identifier": unique_call_identifier,
            "custom_parameters": custom_parameters,
        }
        status, data = await self._authed_post(self.click_to_call_url, body)
        if (
            status != 200
            or not isinstance(data, dict)
            or data.get("status") != "SUCCESS"
        ):
            message = data.get("message") if isinstance(data, dict) else data
            raise PulseAPIError(
                f"Pulse click-to-call failed (HTTP {status}): {message}",
                status_code=status,
            )
        return data

    async def map_inbound_number(
        self, *, cli_number: str, wss_url: str, frequency: int = 8000
    ) -> Dict[str, Any]:
        body = {
            "clinumbername": to_pulse_number(cli_number),
            "wssurl": wss_url,
            "frequency": str(frequency),
        }
        url = f"{self.api_base_url}/telephony/clinumber/map/callflow/integration"
        status, data = await self._authed_post(url, body)
        if status != 200:
            message = data.get("message") if isinstance(data, dict) else data
            raise PulseAPIError(
                f"Pulse inbound mapping failed (HTTP {status}): {message}",
                status_code=status,
            )
        return data if isinstance(data, dict) else {"raw": data}

    async def fetch_call_log(
        self, unique_call_identifier: str
    ) -> Optional[Dict[str, Any]]:
        """Return the first call record, or None when Pulse has none (yet)."""
        status, data = await self._authed_post(
            self.call_log_url, {"unique_call_identifier": unique_call_identifier}
        )
        if status != 200:
            message = data.get("message") if isinstance(data, dict) else data
            raise PulseAPIError(
                f"Pulse call log fetch failed (HTTP {status}): {message}",
                status_code=status,
            )
        if not isinstance(data, dict) or data.get("status") != "SUCCESS":
            return None
        records = data.get("data") or []
        return records[0] if records else None
