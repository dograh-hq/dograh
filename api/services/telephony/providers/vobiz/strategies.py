"""Vobiz call operations made outside the media pipeline."""

from typing import Any, Dict

import aiohttp
from loguru import logger
from pipecat.serializers.call_strategies import HangupStrategy


class VobizHangupStrategy(HangupStrategy):
    """Terminate a Vobiz call through its Plivo-compatible Calls REST API."""

    async def execute_hangup(self, context: Dict[str, Any]) -> bool:
        call_id = context["call_id"]
        auth_id = context["auth_id"]
        auth_token = context["auth_token"]

        if not call_id or not auth_id or not auth_token:
            logger.warning("Cannot hang up Vobiz call: missing call ID or credentials")
            return False

        endpoint = f"https://api.vobiz.ai/api/v1/Account/{auth_id}/Call/{call_id}/"
        headers = {"X-Auth-ID": auth_id, "X-Auth-Token": auth_token}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.delete(endpoint, headers=headers) as response:
                    if response.status in (204, 404):
                        return True
                    body = await response.text()
                    logger.error(
                        f"Failed to terminate Vobiz call {call_id}: "
                        f"status={response.status} body={body}"
                    )
                    return False
        except Exception as exc:
            logger.exception(f"Failed to hang up Vobiz call: {exc}")
            return False
