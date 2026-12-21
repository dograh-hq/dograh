"""ARI-specific call operation strategies.

This module contains the business logic for Asterisk ARI call operations.
"""

import asyncio
from typing import TYPE_CHECKING, Any, Dict

from loguru import logger

from api.utils.outbound_sessions import user_aiohttp_session
from pipecat.serializers.call_strategies import HangupStrategy, TransferStrategy

from .channel_registry import channel_key

if TYPE_CHECKING:
    from .external_pbx import ExternalPBXAdapter

# How often to re-check whether the external PBX has dropped the channel yet.
# Short enough that a prompt BYE barely delays teardown, long enough that a PBX
# which never sends one costs a couple of dozen ARI reads rather than hundreds.
_BYE_POLL_INTERVAL_SECS = 0.15


class ARIBridgeSwapStrategy(TransferStrategy):
    """Implements bridge swap transfer for Asterisk ARI.

    This strategy handles transferring calls by swapping channels in existing
    bridges, managing transfer contexts, and publishing
    transfer completion events.
    """

    def __init__(self, organization_id: int, configuration_id: int):
        self.organization_id = organization_id
        self.configuration_id = configuration_id

    async def execute_transfer(self, context: Dict[str, Any]) -> bool:
        """Execute bridge swap transfer for Asterisk ARI."""
        redis = None
        try:
            import redis.asyncio as aioredis
            from aiohttp import BasicAuth

            channel_id = context["channel_id"]
            ari_endpoint = context["ari_endpoint"]
            app_name = context["app_name"]
            app_password = context["app_password"]

            if not channel_id or not ari_endpoint:
                logger.warning(
                    "Cannot execute transfer: missing channel_id or ari_endpoint"
                )
                return False

            logger.info(
                f"[ARI Transfer] Executing bridge swap for channel {channel_id}"
            )

            from api.constants import REDIS_URL
            from api.db import db_client
            from api.services.telephony.call_transfer_manager import (
                get_call_transfer_manager,
            )

            auth = BasicAuth(app_name, app_password)

            # Get call transfer manager instance
            call_transfer_manager = await get_call_transfer_manager()

            # 1. Find active transfer context for this caller channel
            transfer_context = (
                await call_transfer_manager.find_transfer_context_for_call(
                    channel_id, ari_configuration_id=self.configuration_id
                )
            )
            if not transfer_context:
                logger.error(
                    f"[ARI Transfer] No active transfer context found for caller {channel_id}"
                )
                return False

            logger.info(
                f"[ARI Transfer] Found transfer context: {transfer_context.transfer_id}, "
                f"destination: {transfer_context.call_sid}"
            )

            # 2. Get workflow run to find current bridge and external media channel
            redis = aioredis.from_url(REDIS_URL, decode_responses=True)
            workflow_run_id = await redis.get(
                channel_key(self.configuration_id, channel_id)
            )
            if not workflow_run_id:
                logger.error(
                    f"[ARI Transfer] No workflow run found for caller {channel_id}"
                )
                return False

            if (
                not self.organization_id
                or not self.configuration_id
                or transfer_context.workflow_run_id != int(workflow_run_id)
            ):
                return False
            workflow_run = await db_client.get_workflow_run(
                int(workflow_run_id), organization_id=self.organization_id
            )
            if (
                not workflow_run
                or workflow_run.mode != "ari"
                or workflow_run.is_completed
                or (workflow_run.initial_context or {}).get(
                    "telephony_configuration_id"
                )
                != self.configuration_id
                or (workflow_run.gathered_context or {}).get("call_id") != channel_id
            ):
                logger.error(
                    f"[ARI Transfer] No workflow context found for run {workflow_run_id}"
                )
                return False

            ctx = workflow_run.gathered_context
            bridge_id = ctx.get("bridge_id")
            ext_channel_id = ctx.get("ext_channel_id")

            if not bridge_id or not ext_channel_id:
                logger.error(
                    f"[ARI Transfer] Missing bridge/external channel info: {ctx}"
                )
                return False

            destination_channel_id = transfer_context.call_sid
            if not destination_channel_id:
                logger.error(
                    "[ARI Transfer] No destination channel in transfer context"
                )
                return False

            logger.info(
                f"[ARI Transfer] Bridge swap: bridge={bridge_id}, caller={channel_id}, "
                f"destination={destination_channel_id}, ext_media={ext_channel_id}"
            )

            # 3. Set transfer state to prevent StasisEnd auto-teardown and
            # persist the transferred pair for post-handoff participant cleanup.
            await db_client.update_workflow_run(
                run_id=int(workflow_run_id),
                organization_id=self.organization_id,
                gathered_context={
                    "transfer_state": "in-progress",
                    "transfer_bridge_id": bridge_id,
                    "transfer_caller_channel_id": channel_id,
                    "transfer_destination_channel_id": destination_channel_id,
                },
            )
            logger.debug(
                f"[ARI Transfer] Set transfer_state=in-progress for workflow {workflow_run_id}"
            )

            # 4. Execute bridge swap operations via ARI REST API
            async with user_aiohttp_session() as session:
                # Add destination channel to existing bridge
                add_url = f"{ari_endpoint}/ari/bridges/{bridge_id}/addChannel"
                async with session.post(
                    add_url, auth=auth, params={"channel": destination_channel_id}
                ) as response:
                    if response.status in (200, 204):
                        logger.info(
                            f"[ARI Transfer] Added destination {destination_channel_id} to bridge {bridge_id}"
                        )
                        # Let ari_manager route StasisEnd for the destination leg
                        # back to this workflow after transfer context cleanup.
                        await redis.setex(
                            channel_key(self.configuration_id, destination_channel_id),
                            3600,
                            workflow_run_id,
                        )
                    else:
                        error_text = await response.text()
                        logger.error(
                            f"[ARI Transfer] Failed to add destination to bridge: {response.status} {error_text}"
                        )
                        return False

                # Remove external media channel from bridge
                remove_url = f"{ari_endpoint}/ari/bridges/{bridge_id}/removeChannel"
                async with session.post(
                    remove_url, auth=auth, params={"channel": ext_channel_id}
                ) as response:
                    if response.status in (200, 204):
                        logger.info(
                            f"[ARI Transfer] Removed external media {ext_channel_id} from bridge {bridge_id}"
                        )
                    else:
                        error_text = await response.text()
                        logger.error(
                            f"[ARI Transfer] Failed to remove external media from bridge: {response.status} {error_text}"
                        )

                # Hang up the external media channel
                hangup_url = f"{ari_endpoint}/ari/channels/{ext_channel_id}"
                async with session.delete(hangup_url, auth=auth) as response:
                    if response.status in (200, 204):
                        logger.info(
                            f"[ARI Transfer] Hung up external media channel {ext_channel_id}"
                        )
                    elif response.status == 404:
                        logger.debug(
                            f"[ARI Transfer] External media channel {ext_channel_id} already gone"
                        )
                    else:
                        error_text = await response.text()
                        logger.warning(
                            f"[ARI Transfer] Failed to hang up external media: {response.status} {error_text}"
                        )

            logger.info(
                f"[ARI Transfer] Bridge swap completed successfully for transfer {transfer_context.transfer_id}, "
                f"caller {channel_id} connected to destination {destination_channel_id} via bridge {bridge_id}"
            )

            # 5. Clean up transfer context after successful completion
            await redis.delete(
                f"ari:transfer_channel:{self.configuration_id}:{destination_channel_id}"
            )

            call_transfer_manager = await get_call_transfer_manager()
            await call_transfer_manager.remove_transfer_context(
                transfer_context.transfer_id
            )
            return True

        except Exception as e:
            logger.exception(f"Failed to execute ARI transfer: {e}")
            return False
        finally:
            if redis is not None:
                await redis.aclose()


class ARIHangupStrategy(HangupStrategy):
    """Implements hangup for Asterisk ARI channels."""

    def __init__(
        self,
        external_pbx_adapter: "ExternalPBXAdapter | None" = None,
        *,
        organization_id: int,
        configuration_id: int,
    ):
        self.organization_id = organization_id
        self.configuration_id = configuration_id
        self._external_pbx_adapter = external_pbx_adapter

    async def execute_hangup(self, context: Dict[str, Any]) -> bool:
        """Hang up the Asterisk channel via ARI REST API."""
        try:
            from aiohttp import BasicAuth

            channel_id = context["channel_id"]
            ari_endpoint = context["ari_endpoint"]
            app_name = context["app_name"]
            app_password = context["app_password"]

            if not channel_id or not ari_endpoint:
                logger.warning(
                    "Cannot hang up Asterisk channel: missing channel_id or ari_endpoint"
                )
                return False

            # The external PBX owns the real customer leg, so it should be the
            # one that ends the call: ask it to hang up, then wait for its BYE.
            # Deleting the channel here instead makes Asterisk originate the
            # BYE, and the PBX records that as Dograh dropping a call it was
            # still running.
            bye_wait_seconds = await self._terminate_external_pbx_if_any(channel_id)

            endpoint = f"{ari_endpoint}/ari/channels/{channel_id}"
            auth = BasicAuth(app_name, app_password)

            async with user_aiohttp_session() as session:
                if bye_wait_seconds > 0 and await self._await_external_pbx_bye(
                    session, endpoint, auth, channel_id, bye_wait_seconds
                ):
                    return True

                async with session.delete(endpoint, auth=auth) as response:
                    if response.status in (200, 204):
                        logger.info(
                            f"Successfully terminated Asterisk channel {channel_id}"
                        )
                        return True
                    elif response.status == 404:
                        logger.debug(
                            f"Asterisk channel {channel_id} was already terminated"
                        )
                        return True
                    else:
                        error_text = await response.text()
                        logger.error(
                            f"Failed to terminate Asterisk channel {channel_id}: "
                            f"Status {response.status}, Response: {error_text}"
                        )
                        return False

        except Exception as e:
            logger.exception(f"Failed to hang up Asterisk channel: {e}")
            return False

    async def _await_external_pbx_bye(
        self,
        session: Any,
        endpoint: str,
        auth: Any,
        channel_id: str,
        wait_seconds: float,
    ) -> bool:
        """Poll ARI until the external PBX drops the channel, or time out.

        True means the channel is gone -- the PBX sent the BYE and there is
        nothing left to delete. False is the caller's cue to delete it after
        all, so a PBX that accepts the hangup and then does nothing still ends
        the call rather than stranding the channel until pipecat gives up on
        the pipeline.
        """
        import aiohttp

        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + wait_seconds
        logger.info(
            f"[ARI Hangup] External PBX accepted hangup for channel {channel_id}; "
            f"waiting up to {wait_seconds:g}s for its BYE"
        )
        while True:
            try:
                async with session.get(endpoint, auth=auth) as response:
                    if response.status == 404:
                        logger.info(
                            f"[ARI Hangup] External PBX ended channel {channel_id} "
                            f"after {loop.time() - started:.2f}s; no local teardown needed"
                        )
                        return True
                    if response.status != 200:
                        # Without a readable channel state there is no BYE to
                        # wait for; fall back rather than burn the whole budget.
                        logger.warning(
                            f"[ARI Hangup] Cannot read channel {channel_id} while "
                            f"waiting for the external PBX BYE: status {response.status}"
                        )
                        return False
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(
                    f"[ARI Hangup] Failed to poll channel {channel_id} while waiting "
                    f"for the external PBX BYE: {e}"
                )
                return False

            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning(
                    f"[ARI Hangup] External PBX did not end channel {channel_id} "
                    f"within {wait_seconds:g}s; tearing it down from our side"
                )
                return False
            await asyncio.sleep(min(_BYE_POLL_INTERVAL_SECS, remaining))

    async def _terminate_external_pbx_if_any(self, channel_id: str) -> float:
        """If configured, hang up the external PBX's customer leg first.

        Reuses the same channel->run lookup the transfer strategy uses
        (Redis ``ari:channel:{config}:{id}`` -> run_id -> ``initial_context``).

        Returns how long the caller should wait for the PBX to send its own BYE
        before deleting the channel. Zero whenever Dograh has to end the call
        itself: no external PBX, a call already transferred away, a rejected
        hangup, or a lookup that failed -- none of those leave a BYE coming.
        """
        redis = None
        wait_seconds = 0.0
        try:
            import redis.asyncio as aioredis

            from api.constants import REDIS_URL
            from api.db import db_client

            redis = aioredis.from_url(REDIS_URL, decode_responses=True)
            run_id = await redis.get(channel_key(self.configuration_id, channel_id))
            if not run_id:
                return 0.0
            if not self.organization_id or not self.configuration_id:
                return 0.0
            run = await db_client.get_workflow_run(
                int(run_id), organization_id=self.organization_id
            )
            if (
                not run
                or run.mode != "ari"
                or (run.initial_context or {}).get("telephony_configuration_id")
                != self.configuration_id
                or (run.gathered_context or {}).get("call_id") != channel_id
            ):
                return 0.0
            identity = (run.initial_context or {}).get("external_pbx_call")
            # Read the legacy key for calls created before this refactor.
            identity = identity or (run.initial_context or {}).get("upstream_pbx")
            # If the call was already transferred to the external PBX, the customer
            # leg has moved on -- do NOT hang it up (that would drop the transferred
            # customer); just let dograh's own legs tear down below.
            transferred = (run.gathered_context or {}).get("external_pbx_transferred")
            transferred = transferred or (run.gathered_context or {}).get(
                "upstream_transferred"
            )
            if identity and not transferred and self._external_pbx_adapter:
                # The lead write-back deliberately does not happen here. This
                # strategy only runs when Dograh ends the call; when the
                # customer hangs up first Asterisk tears the channel down
                # through StasisEnd and nothing below executes. Disposition and
                # lead fields are written from the workflow completion job
                # instead, which runs for every call -- see
                # api/tasks/workflow_completion.py.
                logger.info(
                    "[ARI Hangup] External PBX call "
                    f"({self._external_pbx_adapter.type}); "
                    f"asking it to end the customer leg"
                )
                result = await self._external_pbx_adapter.hangup(identity)
                if result.ok:
                    wait_seconds = self._external_pbx_adapter.hangup_bye_wait_seconds
                else:
                    logger.warning(
                        f"[ARI Hangup] External PBX rejected hangup: {result.message}"
                    )
        except Exception as e:
            logger.error(f"[ARI Hangup] external PBX terminate check failed: {e}")
        finally:
            if redis is not None:
                try:
                    await redis.aclose()
                except Exception as e:
                    logger.warning(f"[ARI Hangup] failed to close Redis client: {e}")
        return wait_seconds
