"""Pulse (ConnectHub) implementation of the TelephonyProvider interface.

Call model:

* **Outbound** — click-to-call carries the media websocket URL, so there is
  no answer-URL/markup step (same shape as Exotel Connect). The media URL
  minted by ``ws_auth.build_media_ws_url`` is passed as ``ws_url``.
* **Inbound** — Pulse binds a CLI number to one fixed websocket URL and opens
  it directly with a ``start`` event; there is no HTTP webhook per call. The
  bound URL is ``/api/v1/telephony/pulse/inbound/{inbound_ws_token}`` (see
  ``routes.py``), which creates the workflow run on connect.
* **Status** — Pulse has no status callbacks. Unanswered outbound calls are
  detected by a watchdog (the media socket never connected), and the call log
  API backfills duration/disposition/recording after a call ends.
"""

import asyncio
import json
import uuid
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set

from fastapi import Response
from loguru import logger

from api.enums import TelephonyCallStatus, WorkflowRunMode, WorkflowRunState
from api.services.telephony import ws_auth
from api.services.telephony.base import (
    CallInitiationResult,
    NormalizedInboundData,
    ProviderSyncResult,
    TelephonyProvider,
)
from api.utils.common import get_backend_endpoints

from .client import PulseAPIError, PulseClient, disposition_to_status
from .cost_tracing import trace_pulse_minutes
from .serializers import PULSE_SAMPLE_RATE

if TYPE_CHECKING:
    from fastapi import WebSocket

INBOUND_WS_PATH = "/api/v1/telephony/pulse/inbound"
HANDSHAKE_TIMEOUT_S = 10.0
# How long an outbound call may go without Pulse opening the media socket
# before it is treated as not connected. Must exceed Pulse's ring timeout.
UNANSWERED_TIMEOUT_S = 90.0
# Call log records can lag the call; retry the post-call backfill on this
# schedule (seconds after hangup). Records expire after one hour.
CALL_LOG_BACKFILL_DELAYS_S = (15.0, 45.0, 120.0)

# Strong references so fire-and-forget tasks are not garbage collected.
_BACKGROUND_TASKS: Set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


class PulseHandshakeError(Exception):
    """The Pulse media socket did not open with ``connected`` + ``start``."""

    def __init__(self, reason: str, code: int = 4400):
        super().__init__(reason)
        self.reason = reason
        self.code = code


async def read_pulse_handshake(websocket: "WebSocket") -> Dict[str, Any]:
    """Consume ``connected`` and ``start`` and return the start message.

    Bounded by ``HANDSHAKE_TIMEOUT_S`` so an idle socket cannot hold a slot.
    """
    try:
        first = json.loads(
            await asyncio.wait_for(websocket.receive_text(), HANDSHAKE_TIMEOUT_S)
        )
        if first.get("event") == "start":
            start_msg = first  # tolerate a missing "connected" frame
        elif first.get("event") == "connected":
            start_msg = json.loads(
                await asyncio.wait_for(websocket.receive_text(), HANDSHAKE_TIMEOUT_S)
            )
        else:
            raise PulseHandshakeError(
                f"Expected connected event, got {first.get('event')!r}"
            )
    except asyncio.TimeoutError as e:
        raise PulseHandshakeError("Handshake timeout", code=4408) from e
    except json.JSONDecodeError as e:
        raise PulseHandshakeError("Malformed handshake message") from e

    if start_msg.get("event") != "start" or not isinstance(
        start_msg.get("start"), dict
    ):
        raise PulseHandshakeError("Expected start event")

    start = start_msg["start"]
    if not (start.get("stream_sid") or start_msg.get("stream_sid")) or not start.get(
        "call_sid"
    ):
        raise PulseHandshakeError("Missing stream identifiers")
    return start_msg


def stream_ids(start_msg: Dict[str, Any]) -> tuple[str, str]:
    start = start_msg.get("start") or {}
    stream_sid = start.get("stream_sid") or start_msg.get("stream_sid")
    return str(stream_sid), str(start.get("call_sid"))


class PulseProvider(TelephonyProvider):
    PROVIDER_NAME = WorkflowRunMode.PULSE.value
    WEBHOOK_ENDPOINT = "pulse"

    def __init__(self, config: Dict[str, Any]):
        self.accountcode = config.get("accountcode")
        self.membername = config.get("membername")
        self.memberpassword = config.get("memberpassword")
        self.api_base_url = config.get("api_base_url")
        self.click_to_call_url = config.get("click_to_call_url")
        self.call_log_url = config.get("call_log_url")
        self.inbound_ws_token = config.get("inbound_ws_token")
        self.from_numbers = config.get("from_numbers", [])
        if isinstance(self.from_numbers, str):
            self.from_numbers = [self.from_numbers]
        self.default_from_number = config.get("default_from_number")

    # ------------------------------------------------------------------ helpers

    @property
    def client(self) -> PulseClient:
        return PulseClient(
            accountcode=self.accountcode or "",
            membername=self.membername or "",
            memberpassword=self.memberpassword or "",
            api_base_url=self.api_base_url,
            click_to_call_url=self.click_to_call_url,
            call_log_url=self.call_log_url,
        )

    def build_inbound_ws_url(self, wss_backend_endpoint: str) -> str:
        if not self.inbound_ws_token:
            raise ValueError(
                "Pulse configuration is missing its inbound websocket token"
            )
        return f"{wss_backend_endpoint.rstrip('/')}{INBOUND_WS_PATH}/{self.inbound_ws_token}"

    # ----------------------------------------------------------------- outbound

    async def initiate_call(
        self,
        to_number: str,
        webhook_url: str,
        workflow_run_id: Optional[int] = None,
        from_number: Optional[str] = None,
        **kwargs: Any,
    ) -> CallInitiationResult:
        """Place an outbound call via Pulse click-to-call.

        ``webhook_url`` is ignored: the media websocket URL travels in the
        click-to-call request itself.
        """
        if not self.validate_config():
            raise ValueError("Pulse provider not properly configured")

        workflow_id = kwargs["workflow_id"]
        organization_id = kwargs["organization_id"]

        from_number = self.select_from_number(from_number)
        if not from_number:
            raise ValueError(
                "No phone numbers configured for Pulse. Add the Pulse agent/CLI "
                "number to use as caller ID."
            )

        _, wss_backend_endpoint = await get_backend_endpoints()
        ws_url = ws_auth.build_media_ws_url(
            wss_backend_endpoint, workflow_id, organization_id, workflow_run_id
        )
        # Pulse echoes this back as start.call_sid and keys the call log on it.
        call_id = f"dograh-{workflow_run_id or 0}-{uuid.uuid4().hex[:8]}"

        logger.info(
            f"[Pulse] Initiating call to={to_number} from={from_number} "
            f"run={workflow_run_id} call_id={call_id}"
        )
        try:
            response = await self.client.click_to_call(
                ws_url=ws_url,
                agent_phone_number=from_number,
                user_phone_number=to_number,
                unique_call_identifier=call_id,
                custom_parameters={
                    "workflow_run_id": str(workflow_run_id or ""),
                    "workflow_id": str(workflow_id),
                },
            )
        except PulseAPIError as e:
            logger.error(f"[Pulse] click-to-call failed for run {workflow_run_id}: {e}")
            raise

        if workflow_run_id:
            _spawn(self._watch_unanswered(workflow_run_id, call_id))

        return CallInitiationResult(
            call_id=call_id,
            status=TelephonyCallStatus.INITIATED.value,
            caller_number=from_number,
            provider_metadata={"call_id": call_id},
            raw_response=response,
        )

    async def _watch_unanswered(self, workflow_run_id: int, call_id: str) -> None:
        """Close out an outbound run whose media socket never connected."""
        from api.db import db_client

        try:
            await asyncio.sleep(UNANSWERED_TIMEOUT_S)
            run = await db_client.get_workflow_run_by_id(workflow_run_id)
            if (
                not run
                or run.is_completed
                or run.state != WorkflowRunState.INITIALIZED.value
            ):
                return

            record = await self._safe_fetch_call_log(call_id)
            parsed = self.parse_status_callback(record or {"callId": call_id})
            status = TelephonyCallStatus.from_raw(parsed["status"])
            # The socket never opened, so whatever Pulse says, the agent never
            # spoke to anyone; a missing/"answered" record is still not-connected.
            if status in (None, TelephonyCallStatus.COMPLETED):
                parsed["status"] = TelephonyCallStatus.NO_ANSWER.value
            parsed["call_id"] = call_id
            parsed["extra"] = {
                "source": "pulse_unanswered_watchdog",
                "pulse_call_log": record,
            }
            logger.warning(
                f"[Pulse] run {workflow_run_id}: media socket never connected "
                f"within {UNANSWERED_TIMEOUT_S:.0f}s; marking {parsed['status']}"
            )
            await self._apply_status(workflow_run_id, parsed)
        except Exception as e:
            logger.error(
                f"[Pulse] unanswered watchdog failed for run {workflow_run_id}: {e}"
            )

    async def _backfill_call_log(self, workflow_run_id: int, call_id: str) -> None:
        """After hangup, record Pulse's call log (duration, recording) on the run."""
        elapsed = 0.0
        for delay in CALL_LOG_BACKFILL_DELAYS_S:
            await asyncio.sleep(max(delay - elapsed, 0))
            elapsed = delay
            record = await self._safe_fetch_call_log(call_id)
            if not record:
                continue
            parsed = self.parse_status_callback(record)
            parsed["call_id"] = call_id
            parsed["status"] = TelephonyCallStatus.COMPLETED.value
            parsed["extra"] = {"source": "pulse_call_log", **record}
            try:
                await self._apply_status(workflow_run_id, parsed)
            except Exception as e:
                logger.error(
                    f"[Pulse] call log backfill failed for run {workflow_run_id}: {e}"
                )
            try:
                await trace_pulse_minutes(workflow_run_id, parsed.get("duration"))
            except Exception as e:
                logger.error(
                    f"[Pulse] reporting billed minutes failed for run "
                    f"{workflow_run_id}: {e}"
                )
            return
        logger.info(f"[Pulse] no call log record for run {workflow_run_id} ({call_id})")

    async def _safe_fetch_call_log(self, call_id: str) -> Optional[Dict[str, Any]]:
        try:
            return await self.client.fetch_call_log(call_id)
        except Exception as e:
            logger.warning(f"[Pulse] call log fetch failed for {call_id}: {e}")
            return None

    @staticmethod
    async def _apply_status(workflow_run_id: int, parsed: Dict[str, Any]) -> None:
        from api.services.telephony.status_processor import (
            StatusCallbackRequest,
            _process_status_update,
        )

        duration = parsed.get("duration")
        await _process_status_update(
            workflow_run_id,
            StatusCallbackRequest(
                call_id=parsed["call_id"],
                status=parsed["status"],
                from_number=parsed.get("from_number"),
                to_number=parsed.get("to_number"),
                direction=parsed.get("direction"),
                duration=str(duration) if duration not in (None, "") else None,
                extra=parsed.get("extra") or {},
            ),
        )

    async def get_call_status(self, call_id: str) -> Dict[str, Any]:
        if not self.validate_config():
            raise ValueError("Pulse provider not properly configured")
        return await self.client.fetch_call_log(call_id) or {}

    async def get_available_phone_numbers(self) -> List[str]:
        return list(self.from_numbers)

    def validate_config(self) -> bool:
        return bool(self.accountcode and self.membername and self.memberpassword)

    async def validate_phone_number(self, address: str) -> ProviderSyncResult:
        # ConnectHub exposes no number-inventory API. Ownership is enforced by
        # Pulse at call time ("Phone number ... does not exist for this
        # account") and by the inbound mapping call.
        return ProviderSyncResult(ok=True)

    async def get_call_cost(self, call_id: str) -> Dict[str, Any]:
        try:
            record = await self.get_call_status(call_id)
            parsed = self.parse_status_callback(record or {})
            return {
                "cost_usd": 0.0,  # Pulse does not report per-call cost
                "duration": int(parsed.get("duration") or 0),
                "status": parsed.get("status") or "unknown",
                "raw_response": record,
            }
        except Exception as e:
            logger.error(f"Exception fetching Pulse call cost: {e}")
            return {"cost_usd": 0.0, "duration": 0, "status": "error", "error": str(e)}

    def parse_status_callback(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize a Pulse call-log record into the generic status shape."""
        disposition = data.get("disposition")
        status = disposition_to_status(disposition)
        direction = (data.get("direction") or "").lower() or None
        customer = data.get("customerPhone")
        cli = data.get("cliName")
        if direction == "inbound":
            from_number, to_number = customer, cli
        else:
            from_number, to_number = cli, customer
        return {
            "call_id": data.get("callId") or "",
            "status": status.value if status else (disposition or ""),
            "from_number": from_number,
            "to_number": to_number,
            "direction": direction,
            "duration": data.get("duration"),
            "extra": data,
        }

    # ---------------------------------------------------------------- websocket

    async def handle_websocket(
        self,
        websocket: "WebSocket",
        workflow_id: int,
        organization_id: int,
        workflow_run_id: int,
    ) -> None:
        try:
            start_msg = await read_pulse_handshake(websocket)
        except PulseHandshakeError as e:
            logger.error(f"[Pulse] run {workflow_run_id} handshake failed: {e.reason}")
            await websocket.close(code=e.code, reason=e.reason)
            return

        stream_sid, call_sid = stream_ids(start_msg)
        logger.info(
            f"[Pulse] media socket connected run={workflow_run_id} "
            f"stream_sid={stream_sid} call_sid={call_sid}"
        )
        await self.run_stream(
            websocket,
            workflow_id=workflow_id,
            organization_id=organization_id,
            workflow_run_id=workflow_run_id,
            stream_sid=stream_sid,
            call_sid=call_sid,
        )

    async def run_stream(
        self,
        websocket: "WebSocket",
        *,
        workflow_id: int,
        organization_id: int,
        workflow_run_id: int,
        stream_sid: str,
        call_sid: str,
    ) -> None:
        """Run the pipeline on an already-handshaken Pulse socket."""
        from api.services.pipecat.run_pipeline import run_pipeline_telephony

        try:
            await run_pipeline_telephony(
                websocket,
                provider_name=self.PROVIDER_NAME,
                workflow_id=workflow_id,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                call_id=call_sid,
                transport_kwargs={"stream_sid": stream_sid, "call_sid": call_sid},
            )
        finally:
            if self.validate_config():
                _spawn(self._backfill_call_log(workflow_run_id, call_sid))

    # ------------------------------------------------------------------ inbound

    @classmethod
    def can_handle_webhook(
        cls, webhook_data: Dict[str, Any], headers: Dict[str, str]
    ) -> bool:
        # Pulse never POSTs to /inbound/run; inbound arrives on its own socket.
        return False

    @staticmethod
    def parse_inbound_webhook(webhook_data: Dict[str, Any]) -> NormalizedInboundData:
        """Normalize a Pulse websocket ``start`` message."""
        start = webhook_data.get("start") or {}
        direction = (webhook_data.get("call_direction") or "inbound").lower()
        return NormalizedInboundData(
            provider=PulseProvider.PROVIDER_NAME,
            call_id=str(start.get("call_sid") or ""),
            from_number=str(start.get("from") or ""),
            to_number=str(start.get("to") or ""),
            direction="inbound" if direction in ("inbound", "incoming") else direction,
            call_status="in-progress",
            account_id=start.get("account_sid") or None,
            from_country="IN",
            to_country="IN",
            raw_data=webhook_data,
        )

    @staticmethod
    def validate_account_id(config_data: dict, webhook_account_id: str) -> bool:
        if not webhook_account_id:
            return False
        stored = config_data.get("accountcode")
        return bool(stored) and stored == webhook_account_id

    async def verify_inbound_signature(
        self,
        url: str,
        webhook_data: Dict[str, Any],
        headers: Dict[str, str],
        body: str = "",
    ) -> bool:
        # No HTTP webhooks: the inbound socket authenticates by the secret
        # token in its URL. Anything reaching an HTTP path is rejected.
        return False

    async def verify_webhook_signature(
        self, url: str, params: Dict[str, Any], signature: str
    ) -> bool:
        return False

    async def get_webhook_response(
        self, workflow_id: int, organization_id: int, workflow_run_id: int
    ) -> str:
        return ""

    async def start_inbound_stream(
        self,
        *,
        websocket_url: str,
        workflow_run_id: int,
        normalized_data: NormalizedInboundData,
        backend_endpoint: str,
    ) -> Any:
        raise NotImplementedError(
            "Pulse inbound calls connect on /telephony/pulse/inbound/{token}, "
            "not via /inbound/run"
        )

    async def configure_inbound(
        self, address: str, webhook_url: Optional[str]
    ) -> ProviderSyncResult:
        if webhook_url is None:
            # ConnectHub has no unmap call. The number keeps pointing at our
            # socket, which rejects calls for numbers with no inbound workflow.
            return ProviderSyncResult(ok=True)
        if not self.validate_config():
            return ProviderSyncResult(
                ok=False, message="Pulse credentials are incomplete"
            )
        try:
            _, wss_backend_endpoint = await get_backend_endpoints()
            wss_url = self.build_inbound_ws_url(wss_backend_endpoint)
            await self.client.map_inbound_number(
                cli_number=address, wss_url=wss_url, frequency=PULSE_SAMPLE_RATE
            )
        except (PulseAPIError, ValueError) as e:
            logger.error(f"[Pulse] inbound mapping failed for {address}: {e}")
            return ProviderSyncResult(ok=False, message=str(e))
        logger.info(f"[Pulse] mapped inbound number {address} to Dograh")
        return ProviderSyncResult(ok=True)

    @staticmethod
    def generate_validation_error_response(error_type) -> Response:
        from api.errors.telephony_errors import TELEPHONY_ERROR_MESSAGES, TelephonyError

        message = TELEPHONY_ERROR_MESSAGES.get(
            error_type, TELEPHONY_ERROR_MESSAGES[TelephonyError.GENERAL_AUTH_FAILED]
        )
        return Response(
            content=json.dumps({"error": str(error_type), "message": message}),
            media_type="application/json",
            status_code=400,
        )

    @staticmethod
    def generate_error_response(error_type: str, message: str):
        return Response(
            content=json.dumps({"error": error_type, "message": message}),
            media_type="application/json",
            status_code=400,
        )

    # ---------------------------------------------------------------- transfers

    async def transfer_call(
        self,
        destination: str,
        transfer_id: str,
        conference_name: str,
        timeout: int = 30,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        raise NotImplementedError("Pulse provider does not support call transfers")

    def supports_transfers(self) -> bool:
        return False
