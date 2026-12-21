"""Email domains a hosted deployment refuses.

The list lives in MPS so that every hosted region applies the same one. Each
process keeps a copy for a minute. While MPS can't be reached the last copy
stays in force, and a process that never loaded one blocks nothing.
Self-hosted deployments have no list.
"""

import asyncio
import time

import httpx
import idna
from fastapi import HTTPException
from loguru import logger

from api.constants import (
    AUTH_PROVIDER,
    DEPLOYMENT_MODE,
    DOGRAH_MPS_SECRET_KEY,
    MPS_API_URL,
)
from api.db import db_client
from api.db.models import UserModel
from api.services.auth.stack_auth import stackauth

REFRESH_SECONDS = 60
IDNA_DOTS = str.maketrans("\u3002\uff0e\uff61", "...")


class BlockedEmailDomains:
    def __init__(self) -> None:
        self._domains: frozenset[str] = frozenset()
        self._refresh_at = 0.0
        self._refreshing = asyncio.Lock()
        # Stack user id -> (good until, the lookup of their primary email)
        self._owner_emails: dict[str, tuple[float, asyncio.Future[str | None]]] = {}

    @property
    def enabled(self) -> bool:
        return (
            DEPLOYMENT_MODE != "oss"
            and AUTH_PROVIDER == "stack"
            and bool(DOGRAH_MPS_SECRET_KEY)
        )

    async def _fetch(self) -> frozenset[str]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0)) as client:
            response = await client.get(
                f"{MPS_API_URL}/api/v1/email-blocklist/domains",
                headers={"X-Secret-Key": DOGRAH_MPS_SECRET_KEY},
            )
            response.raise_for_status()
        return frozenset(response.json()["domains"])

    async def _current(self) -> frozenset[str]:
        if time.monotonic() >= self._refresh_at:
            # Callers wait for the fetch in flight instead of reading the list
            # it replaces, which before the first fetch is empty.
            async with self._refreshing:
                if time.monotonic() >= self._refresh_at:
                    try:
                        self._domains = await self._fetch()
                    except Exception as exc:
                        logger.warning(
                            f"Could not refresh blocked email domains: {exc}"
                        )
                    self._refresh_at = time.monotonic() + REFRESH_SECONDS
        return self._domains

    async def blocks(self, email: str | None) -> bool:
        """Whether the address is on a blocked domain or one of its subdomains."""
        if not email or not self.enabled:
            return False
        domains = await self._current()
        domain = email.rsplit("@", 1)[-1].strip()
        # MPS stores IDNA in ASCII. Stack may return the Unicode spelling.
        while not domain.isascii():
            try:
                domain = idna.encode(domain, uts46=True).decode("ascii")
            except idna.IDNAError:
                # Skip the malformed label at the first IDNA dot and retry its parent.
                domain = domain.translate(IDNA_DOTS).partition(".")[2]
        labels = domain.lower().rstrip(".").split(".")
        return any(
            ".".join(labels[index:]) in domains for index in range(len(labels) - 1)
        )

    async def owner_email(self, owner: UserModel) -> str | None:
        """The primary email Stack holds now for an API key's owner.

        Keys never reach Stack, so the users table learns of a changed email
        only at the owner's next sign-in. Stack is asked at most once a minute
        per owner, and the stored email stands in while it can't answer.
        """
        cached = self._owner_emails.get(owner.provider_id)
        if cached is None or time.monotonic() >= cached[0]:
            # The lookup itself is cached, so concurrent callers share it.
            cached = (
                time.monotonic() + REFRESH_SECONDS,
                asyncio.ensure_future(self._stack_email(owner)),
            )
            self._owner_emails[owner.provider_id] = cached
        # Shielded: a caller that goes away doesn't cancel the others' lookup.
        return await asyncio.shield(cached[1])

    async def _stack_email(self, owner: UserModel) -> str | None:
        try:
            stack_user = await stackauth.get_user_by_id(owner.provider_id)
            return stack_user.get("primary_email") or owner.email
        except Exception as exc:
            logger.warning(f"Could not read the Stack email of user {owner.id}: {exc}")
            return owner.email


blocked_email_domains = BlockedEmailDomains()


async def refuse_blocked_email(email: str | None) -> None:
    if await blocked_email_domains.blocks(email):
        raise HTTPException(status_code=403, detail="This account has been disabled.")


async def refuse_blocked_key_owner(owner: UserModel | None) -> None:
    """For API keys, which act as their owner without the owner's session."""
    if owner and blocked_email_domains.enabled:
        await refuse_blocked_email(await blocked_email_domains.owner_email(owner))


async def refuse_blocked_user(user_id: int) -> None:
    """For callers holding only the key owner's id. Reads the user only when a list applies."""
    if blocked_email_domains.enabled:
        await refuse_blocked_key_owner(await db_client.get_user_by_id(user_id))
