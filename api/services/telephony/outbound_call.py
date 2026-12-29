"""Place calls and persist the provider identity without retrying a live call."""

import asyncio
import hashlib
import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import aiohttp
from loguru import logger

from api.services.call_concurrency import call_concurrency
from api.services.call_concurrency.rate_limiter import rate_limiter
from api.services.enterprise import enterprise
from api.services.telephony.base import (
    CallInitiationResult,
    CallInitiationUncertainError,
)
from api.services.workflow_run_failure import mark_workflow_run_failed


async def check_outbound_policy(organization_id: int, phone: str) -> None:
    policy = enterprise().outbound_policy
    if policy is not None:
        await policy(organization_id, phone)


@dataclass(frozen=True)
class OutboundAttempt:
    """One placement, including any idempotent retries made by the provider.

    Store only the digest on the run before dispatch. Most providers forward
    arbitrary kwargs to their API, so only opt-in adapters receive the nonce.
    """

    token: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.token.encode()).hexdigest()

    async def place(self, provider, **kwargs) -> CallInitiationResult:
        if getattr(provider, "SUPPORTS_ATTEMPT_ID", False) is True:
            kwargs["attempt_id"] = self.token
        try:
            result = await provider.initiate_call(**kwargs)
        except CallInitiationUncertainError:
            raise
        except aiohttp.ClientConnectorError:
            # A failed connection never submitted the request.
            raise
        except (
            TimeoutError,
            ConnectionError,
            aiohttp.ClientConnectionError,
            aiohttp.ClientPayloadError,
            aiohttp.ContentTypeError,
            json.JSONDecodeError,
        ) as exc:
            raise CallInitiationUncertainError(
                "The provider did not confirm call placement"
            ) from exc
        call_id = (result.provider_metadata or {}).get("call_id") or result.call_id
        if not isinstance(call_id, str) or not call_id.strip():
            raise CallInitiationUncertainError("The provider returned no call ID")
        return result

    async def place_interactive(
        self,
        db,
        provider,
        *,
        config_id: int,
        workflow_run_id: int,
        organization_id: int,
        to_number: str,
        **kwargs,
    ):
        """Reserve capacity until a verified callback or the voice deadline."""
        try:
            await check_outbound_policy(organization_id, to_number)
        except asyncio.CancelledError:
            # The slot is bound, but no request could have reached the carrier.
            # Cancellation inside place() below has different ownership rules.
            try:
                await mark_workflow_run_failed(
                    workflow_run_id,
                    "Call cancelled before dispatch",
                    organization_id=organization_id,
                )
            finally:
                await call_concurrency.release_workflow_run_slot(workflow_run_id)
            raise

        try:
            return await self.place(
                provider,
                to_number=to_number,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                **kwargs,
            )
        except (CallInitiationUncertainError, asyncio.CancelledError) as exc:
            now = datetime.now(UTC)
            # A bookkeeping error cannot turn a potentially live call into a
            # rejection. The original startup deadline survives the failure.
            try:
                await db.record_uncertain_outbound_call(
                    workflow_run_id,
                    organization_id=organization_id,
                    config_id=config_id,
                    provider=provider.PROVIDER_NAME,
                    attempt_digest=self.digest,
                    error=str(exc) or "Call startup interrupted",
                    started_at=now,
                    deadline=now + timedelta(seconds=rate_limiter.stale_call_timeout),
                )
            except Exception:
                logger.exception(
                    "Could not shorten startup deadline for run {}", workflow_run_id
                )
            raise


async def save_outbound_call(
    db,
    run_id: int,
    result: CallInitiationResult,
    gathered_context: dict,
    initial_context: dict,
    *,
    organization_id: int,
    config_id: int,
) -> None:
    # A successful dial may already have live media. Never report it as a
    # rejection or invite a second dial just because optional metadata failed.
    call_id = gathered_context.get("call_id") or result.call_id
    try:
        await db.update_workflow_run(
            run_id=run_id,
            organization_id=organization_id,
            gathered_context={**gathered_context, "call_id": call_id},
            initial_context=initial_context,
        )
    except Exception:
        logger.warning("Retrying just the provider binding for outbound run {}", run_id)
        try:
            await db.update_workflow_run(
                run_id=run_id,
                organization_id=organization_id,
                only_if_unfinished=True,
                initial_context={"telephony_configuration_id": config_id},
                gathered_context={"call_id": call_id},
            )
        except Exception:
            # A callback can still bind it. If none arrives, the existing
            # startup deadline covers runs that never acquired media.
            logger.exception("Could not save outbound call binding for run {}", run_id)
