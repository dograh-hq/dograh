"""Email domains a hosted deployment refuses.

The list lives in MPS so that every hosted region applies the same one. Each
process keeps a copy for a minute. While MPS can't be reached the last copy
stays in force, and a process that never loaded one blocks nothing.
Self-hosted deployments have no list.
"""

import time

import httpx
from fastapi import HTTPException
from loguru import logger

from api.constants import DEPLOYMENT_MODE, DOGRAH_MPS_SECRET_KEY, MPS_API_URL
from api.db import db_client

REFRESH_SECONDS = 60


class BlockedEmailDomains:
    def __init__(self) -> None:
        self._domains: frozenset[str] = frozenset()
        self._refresh_at = 0.0

    @property
    def enabled(self) -> bool:
        return DEPLOYMENT_MODE != "oss" and bool(DOGRAH_MPS_SECRET_KEY)

    async def _fetch(self) -> frozenset[str]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0)) as client:
            response = await client.get(
                f"{MPS_API_URL}/api/v1/email-blocklist/domains",
                headers={"X-Secret-Key": DOGRAH_MPS_SECRET_KEY},
            )
            response.raise_for_status()
        return frozenset(response.json()["domains"])

    async def blocks(self, email: str | None) -> bool:
        """Whether the address is on a blocked domain or one of its subdomains."""
        if not email or not self.enabled:
            return False
        if time.monotonic() >= self._refresh_at:
            # Claimed before the request, so concurrent callers don't fetch too
            # and a failed fetch is retried a minute later.
            self._refresh_at = time.monotonic() + REFRESH_SECONDS
            try:
                self._domains = await self._fetch()
            except Exception as exc:
                logger.warning(f"Could not refresh blocked email domains: {exc}")
        labels = email.rsplit("@", 1)[-1].strip().lower().rstrip(".").split(".")
        return any(
            ".".join(labels[index:]) in self._domains
            for index in range(len(labels) - 1)
        )


blocked_email_domains = BlockedEmailDomains()


async def refuse_blocked_email(email: str | None) -> None:
    if await blocked_email_domains.blocks(email):
        raise HTTPException(status_code=403, detail="This account has been disabled.")


async def refuse_blocked_user(user_id: int) -> None:
    """For callers holding only the user's id. Reads the user only when a list applies."""
    if blocked_email_domains.enabled:
        user = await db_client.get_user_by_id(user_id)
        await refuse_blocked_email(user.email if user else None)
