"""
Vobiz implementation of the TelephonyProvider interface.
"""

import base64
import hashlib
import hmac
import json
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from urllib.parse import quote, urlparse, urlunparse

import aiohttp
from fastapi import HTTPException
from loguru import logger

from api.enums import TelephonyCallStatus, WorkflowRunMode
from api.services.telephony import ws_auth
from api.services.telephony.base import (
    CallInitiationResult,
    CallInitiationUncertainError,
    CarrierCallRecord,
    NormalizedInboundData,
    ProviderPhoneNumberLookupError,
    ProviderSyncResult,
    TelephonyProvider,
    attempt_callback_url,
    placement_payload,
)
from api.services.telephony.providers.vobiz.strategies import VobizHangupStrategy
from api.services.telephony.stream_start import (
    StreamStartTimeout,
    end_unstarted_run,
    receive_handshake_frame,
)
from api.utils.common import get_backend_endpoints
from api.utils.telephony_address import normalize_telephony_address

if TYPE_CHECKING:
    from fastapi import WebSocket


class VobizProvider(TelephonyProvider):
    """
    Vobiz implementation of TelephonyProvider.
    Vobiz uses Plivo-compatible API and WebSocket protocol.
    """

    SUPPORTS_ATTEMPT_ID = True
    PROVIDER_NAME = WorkflowRunMode.VOBIZ.value
    WEBHOOK_ENDPOINT = "vobiz-xml"

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize VobizProvider with configuration.

        Args:
            config: Dictionary containing:
                - auth_id: Vobiz Account ID (e.g., MA_SYQRLN1K)
                - auth_token: Vobiz Auth Token
                - application_id: Vobiz Application ID whose answer_url is
                    updated by ``configure_inbound``
                - from_numbers: List of phone numbers to use (E.164 format without +)
        """
        self.auth_id = config.get("auth_id")
        self.auth_token = config.get("auth_token")
        self.application_id = config.get("application_id")
        self.from_numbers = config.get("from_numbers", [])
        self.default_from_number = config.get("default_from_number")

        # Handle both single number (string) and multiple numbers (list)
        if isinstance(self.from_numbers, str):
            self.from_numbers = [self.from_numbers]

        self.base_url = "https://api.vobiz.ai/api"

    async def initiate_call(
        self,
        to_number: str,
        webhook_url: str,
        workflow_run_id: Optional[int] = None,
        from_number: Optional[str] = None,
        *,
        attempt_id: str | None = None,
        **kwargs: Any,
    ) -> CallInitiationResult:
        """
        Initiate an outbound call via Vobiz.

        Vobiz API differences from Twilio:
        - Uses X-Auth-ID and X-Auth-Token headers instead of Basic Auth
        - Expects JSON body instead of form data
        - Phone numbers in E.164 format WITHOUT + prefix (e.g., 14155551234)
        - Returns "call_uuid" instead of "sid"
        """
        if not self.validate_config():
            raise ValueError("Vobiz provider not properly configured")

        endpoint = f"{self.base_url}/v1/Account/{self.auth_id}/Call/"

        from_number = self.select_from_number(from_number)
        logger.info(f"Selected Vobiz phone number {from_number} for outbound call")

        # Remove + prefix if present (Vobiz expects E.164 without +)
        to_number_clean = to_number.lstrip("+")
        from_number_clean = from_number.lstrip("+")

        # Prepare call data (JSON format)
        data = {
            "from": from_number_clean,
            "to": to_number_clean,
            "answer_url": webhook_url,
            "answer_method": "POST",
        }

        # Add hangup callback if workflow_run_id provided
        if workflow_run_id:
            backend_endpoint, _ = await get_backend_endpoints()
            hangup_url = f"{backend_endpoint}/api/v1/telephony/vobiz/hangup-callback/{workflow_run_id}"
            ring_url = f"{backend_endpoint}/api/v1/telephony/vobiz/ring-callback/{workflow_run_id}"
            data.update(
                {
                    "hangup_url": attempt_callback_url(hangup_url, attempt_id),
                    "hangup_method": "POST",
                    "ring_url": ring_url,
                    "ring_method": "POST",
                }
            )

        # Add optional parameters
        data.update(kwargs)

        # Make the API request
        headers = {
            "X-Auth-ID": self.auth_id,
            "X-Auth-Token": self.auth_token,
            "Content-Type": "application/json",
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(endpoint, json=data, headers=headers) as response:
                if response.status != 201:
                    error_data = await response.text()
                    raise HTTPException(
                        status_code=response.status,
                        detail=f"Failed to initiate Vobiz call: {error_data}",
                    )

                response_data = placement_payload(await response.json())

                # Extract call_uuid with multiple fallback options
                call_id = (
                    response_data.get("call_uuid")
                    or response_data.get("CallUUID")
                    or response_data.get("request_uuid")
                    or response_data.get("RequestUUID")
                )

                if not call_id:
                    raise CallInitiationUncertainError("No call ID returned by Vobiz")

                return CallInitiationResult(
                    call_id=call_id,
                    status="queued",  # Vobiz returns "message": "call fired"
                    caller_number=from_number,
                    provider_metadata={
                        "call_id": call_id,
                        "vobiz_request_uuid": response_data.get("request_uuid")
                        or response_data.get("RequestUUID"),
                    },
                    raw_response=response_data,
                )

    def parse_call_record(self, data: dict) -> CarrierCallRecord:
        return CarrierCallRecord.from_status(
            data.get("call_uuid") or data.get("CallUUID"),
            data.get("to_number") or data.get("to") or data.get("To"),
            data.get("status") or data.get("call_status") or data.get("CallStatus"),
        )

    async def get_call_status(self, call_id: str) -> Dict[str, Any]:
        """
        Get the current status of a Vobiz call (CDR).

        Vobiz returns:
        - call_uuid, status, duration, billed_duration
        - call_rate, total_cost (for billing)
        """
        if not self.validate_config():
            raise ValueError("Vobiz provider not properly configured")

        endpoint = f"{self.base_url}/v1/Account/{self.auth_id}/Call/{call_id}/"

        headers = {"X-Auth-ID": self.auth_id, "X-Auth-Token": self.auth_token}

        async with aiohttp.ClientSession() as session:
            async with session.get(endpoint, headers=headers) as response:
                if response.status != 200:
                    error_data = await response.text()
                    logger.error(f"Failed to get Vobiz call status: {error_data}")
                    raise Exception(f"Failed to get call status: {error_data}")

                return await response.json()

    async def get_available_phone_numbers(self) -> List[str]:
        """
        Get list of available Vobiz phone numbers.
        """
        return self.from_numbers

    def validate_config(self) -> bool:
        """
        Validate Vobiz configuration.
        """
        return bool(self.auth_id and self.auth_token and self.from_numbers)

    async def verify_webhook_signature(
        self,
        url: str,
        params: Dict[str, Any],
        signature: str,
        nonce: str = None,
        body: str = "",
        signature_version: str = "v3",
    ) -> bool:
        """
        Verify Vobiz webhook signature for security.

        Vobiz signs the callback base URL (query parameters stripped) with
        the account auth token and a request nonce:
        - V2: base64(HMAC-SHA256(auth_token, baseURL + nonce))
        - V3: base64(HMAC-SHA256(auth_token, baseURL + "." + nonce))
        """
        if not signature or not nonce:
            logger.warning("Missing signature or nonce headers for Vobiz webhook")
            return False

        if not self.auth_token:
            logger.error(
                "No auth_token available for Vobiz webhook signature verification"
            )
            return False

        version = signature_version.lower()
        if version not in {"v2", "v3"}:
            logger.warning(f"Unsupported Vobiz signature version: {signature_version}")
            return False

        parsed_url = urlparse(url)
        base_url = urlunparse(
            (parsed_url.scheme, parsed_url.netloc, parsed_url.path, "", "", "")
        )
        signed_payload = base_url + (f".{nonce}" if version == "v3" else nonce)
        expected_signature = base64.b64encode(
            hmac.new(
                self.auth_token.encode("utf-8"),
                signed_payload.encode("utf-8"),
                hashlib.sha256,
            ).digest()
        ).decode("ascii")

        is_valid = hmac.compare_digest(expected_signature, signature)

        if not is_valid:
            logger.warning(
                f"Vobiz webhook signature mismatch. Expected: {expected_signature[:8]}..., Got: {signature[:8]}..."
            )

        return is_valid

    async def get_webhook_response(
        self, workflow_id: int, organization_id: int, workflow_run_id: int
    ) -> str:
        """
        Generate Vobiz XML response for starting a call session.

        Vobiz uses <Stream> element similar to Twilio but with Plivo-compatible attributes:
        - bidirectional: Enable two-way audio
        - audioTrack: Which audio to stream (inbound, outbound, both)
        - contentType: audio/x-mulaw;rate=8000
        """
        _, wss_backend_endpoint = await get_backend_endpoints()
        ws_url = ws_auth.build_media_ws_url(
            wss_backend_endpoint, workflow_id, organization_id, workflow_run_id
        )

        vobiz_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">{ws_url}</Stream>
</Response>"""
        return vobiz_xml

    async def get_call_cost(self, call_id: str) -> Dict[str, Any]:
        """
        Get cost information for a completed Vobiz call.

        Vobiz returns cost in the same CDR endpoint:
        - total_cost: Positive string (e.g., "0.04")
        - call_rate: Per-minute rate (e.g., "0.02")
        - billed_duration: Billable seconds (integer)

        Args:
            call_id: The Vobiz call_uuid

        Returns:
            Dict containing cost information
        """
        endpoint = f"{self.base_url}/v1/Account/{self.auth_id}/Call/{call_id}/"

        try:
            headers = {"X-Auth-ID": self.auth_id, "X-Auth-Token": self.auth_token}

            async with aiohttp.ClientSession() as session:
                async with session.get(endpoint, headers=headers) as response:
                    if response.status != 200:
                        error_data = await response.text()
                        logger.error(f"Failed to get Vobiz call cost: {error_data}")
                        return {
                            "cost_usd": 0.0,
                            "duration": 0,
                            "status": "error",
                            "error": str(error_data),
                        }

                    call_data = await response.json()

                    # Vobiz returns cost as positive string (e.g., "0.04")
                    total_cost_str = call_data.get("total_cost", "0")
                    cost_usd = float(total_cost_str) if total_cost_str else 0.0

                    # Duration is billed_duration in seconds (integer)
                    duration = int(call_data.get("billed_duration", 0))

                    return {
                        "cost_usd": cost_usd,
                        "duration": duration,
                        "status": call_data.get("status", "unknown"),
                        "price_unit": "USD",  # Vobiz always uses USD
                        "call_rate": call_data.get("call_rate", "0"),
                        "raw_response": call_data,
                    }

        except Exception as e:
            logger.error(f"Exception fetching Vobiz call cost: {e}")
            return {"cost_usd": 0.0, "duration": 0, "status": "error", "error": str(e)}

    def parse_status_callback(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parse Vobiz status callback data into generic format.

        Vobiz sends callbacks to hangup_url and ring_url with:
        - call_uuid (instead of CallSid)
        - status, from, to, duration, etc.
        """
        call_status = data.get("CallStatus", "")
        return {
            "call_id": data.get("CallUUID")
            or data.get("call_uuid")
            or data.get("RequestUUID")
            or data.get("request_uuid", ""),
            "status": TelephonyCallStatus.from_raw(call_status) or call_status,
            "from_number": data.get("From"),
            "to_number": data.get("To"),
            "direction": data.get("Direction"),
            "duration": data.get("Duration"),
            "extra": data,
        }

    async def handle_websocket(
        self,
        websocket: "WebSocket",
        workflow_id: int,
        organization_id: int,
        workflow_run_id: int,
    ) -> None:
        """
        Handle Vobiz WebSocket connection using Vobiz WebSocket protocol.

        Extracts stream_id and call_id from the start event and delegates
        message handling to VobizFrameSerializer.
        """
        from api.services.pipecat.run_pipeline import run_pipeline_telephony

        try:
            first_msg = await receive_handshake_frame(
                websocket, awaiting="start", opened_at=time.monotonic()
            )
        except StreamStartTimeout as e:
            await end_unstarted_run(
                websocket,
                workflow_run_id,
                e,
                provider=self.PROVIDER_NAME,
                hang_up=lambda call_id: VobizHangupStrategy().execute_hangup(
                    {
                        "call_id": call_id,
                        "auth_id": self.auth_id,
                        "auth_token": self.auth_token,
                    }
                ),
            )
            return
        start_msg = json.loads(first_msg)
        logger.debug(f"Received the first message: {start_msg}")

        # Validate that this is a start event
        if start_msg.get("event") != "start":
            logger.error(f"Expected 'start' event, got: {start_msg.get('event')}")
            await websocket.close(code=4400, reason="Expected start event")
            return

        logger.debug(f"Vobiz WebSocket connected for workflow_run {workflow_run_id}")

        # Extract stream_id and call_id from the start event
        start_data = start_msg.get("start", {})
        stream_id = start_data.get("streamId")
        call_id = start_data.get("callId")

        if not stream_id or not call_id:
            logger.error(f"Missing streamId or callId in start event: {start_data}")
            await websocket.close(code=4400, reason="Missing streamId or callId")
            return

        logger.info(
            f"[run {workflow_run_id}] Starting Vobiz WebSocket handler - "
            f"stream_id: {stream_id}, call_id: {call_id}"
        )

        # Failures propagate untouched: the pipeline reports them with the
        # traceback, and catching to re-log here would split one failure in two.
        await run_pipeline_telephony(
            websocket,
            provider_name=self.PROVIDER_NAME,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            call_id=call_id,
            transport_kwargs={"stream_id": stream_id, "call_id": call_id},
        )

        logger.info(f"[run {workflow_run_id}] Vobiz pipeline completed")

    # ======== INBOUND CALL METHODS ========

    @classmethod
    def can_handle_webhook(
        cls, webhook_data: Dict[str, Any], headers: Dict[str, str]
    ) -> bool:
        """
        Determine if this provider can handle the incoming webhook.
        Vobiz webhooks contain CallUUID field.
        """
        return "vobiz" in headers.get("user-agent", "").lower()

    @staticmethod
    def parse_inbound_webhook(webhook_data: Dict[str, Any]) -> NormalizedInboundData:
        """
        Parse Vobiz-specific inbound webhook data into normalized format.
        """
        # Vobiz webhooks don't carry country info, and our deployment is
        # India-only today — hardcode "IN" so leading-0 trunk-prefix numbers
        # (e.g. "02271264296") normalize to the right E.164 ("+912271264296").
        # Revisit if/when we onboard a non-Indian Vobiz customer.
        country = "IN"
        from_raw = webhook_data.get("From", "")
        to_raw = webhook_data.get("To", "")
        return NormalizedInboundData(
            provider=VobizProvider.PROVIDER_NAME,
            call_id=webhook_data.get("CallUUID", ""),
            from_number=normalize_telephony_address(
                from_raw, country_hint=country
            ).canonical
            if from_raw
            else "",
            to_number=normalize_telephony_address(
                to_raw, country_hint=country
            ).canonical
            if to_raw
            else "",
            direction=webhook_data.get("Direction", ""),
            call_status=webhook_data.get("CallStatus", ""),
            account_id=webhook_data.get("ParentAuthID"),
            from_country=country,
            to_country=country,
            raw_data=webhook_data,
        )

    @staticmethod
    def validate_account_id(config_data: dict, webhook_account_id: str) -> bool:
        """Validate Vobiz auth_id from webhook matches configuration"""
        if not webhook_account_id:
            return False

        stored_auth_id = config_data.get("auth_id")
        return stored_auth_id == webhook_account_id

    async def verify_inbound_signature(
        self,
        url: str,
        webhook_data: Dict[str, Any],
        headers: Dict[str, str],
        body: str = "",
    ) -> bool:
        """
        Verify the signature of an inbound Vobiz webhook for security.
        Uses Vobiz's documented V3/V2 HMAC-SHA256 callback signatures.
        """
        normalized_headers = {key.lower(): value for key, value in headers.items()}

        signature = normalized_headers.get(
            "x-vobiz-signature-v3"
        ) or normalized_headers.get("x-vobiz-signature-ma-v3", "")
        nonce = normalized_headers.get("x-vobiz-signature-v3-nonce")
        signature_version = "v3"

        if not signature:
            signature = normalized_headers.get(
                "x-vobiz-signature-v2"
            ) or normalized_headers.get("x-vobiz-signature-ma-v2", "")
            nonce = normalized_headers.get("x-vobiz-signature-v2-nonce")
            signature_version = "v2"

        if not signature:
            logger.warning("Inbound Vobiz webhook missing X-Vobiz-Signature-V3/V2")
            return False

        return await self.verify_webhook_signature(
            url,
            webhook_data,
            signature,
            nonce,
            body,
            signature_version=signature_version,
        )

    async def configure_inbound(
        self, address: str, webhook_url: Optional[str]
    ) -> ProviderSyncResult:
        """Attach or detach a Vobiz number from the configured Application.

        Attaching first binds this number to the Application and then updates
        the shared Application ``answer_url``. This ordering avoids changing
        existing numbers when the target number cannot be bound. Detaching
        removes only the number binding; it does not clear the shared
        ``answer_url`` because sibling numbers may still use it.

        API references:
        - Attach: https://vobiz.ai/docs/applications/attach-number
        - Detach: https://vobiz.ai/docs/applications/detach-number
        """
        if not (self.auth_id and self.auth_token):
            return ProviderSyncResult(
                ok=False, message="Vobiz provider not properly configured"
            )

        if not self.application_id:
            return ProviderSyncResult(
                ok=False,
                message=(
                    "Vobiz application_id is not configured. Set it in the "
                    "telephony configuration so inbound webhooks can be "
                    "synced to the right Application."
                ),
            )

        try:
            normalized_address = normalize_telephony_address(address)
        except ValueError as e:
            return ProviderSyncResult(ok=False, message=f"Invalid Vobiz number: {e}")

        if normalized_address.address_type != "pstn":
            return ProviderSyncResult(
                ok=False,
                message="Vobiz Application attachment requires a PSTN phone number",
            )

        encoded_address = quote(normalized_address.canonical, safe="")
        number_endpoint = (
            f"{self.base_url}/v1/Account/{self.auth_id}/numbers/"
            f"{encoded_address}/application"
        )
        app_endpoint = (
            f"{self.base_url}/v1/Account/{self.auth_id}/Application/"
            f"{self.application_id}/"
        )
        data = {
            "answer_url": webhook_url,
            "answer_method": "POST",
        }
        headers = {
            "X-Auth-ID": self.auth_id,
            "X-Auth-Token": self.auth_token,
            "Content-Type": "application/json",
        }

        try:
            async with aiohttp.ClientSession() as session:
                if webhook_url is None:
                    # https://vobiz.ai/docs/applications/detach-number
                    async with session.delete(
                        number_endpoint, headers=headers
                    ) as response:
                        if response.status == 404:
                            logger.info(
                                f"Vobiz number {normalized_address.canonical} "
                                "is already detached or absent from the account"
                            )
                            return ProviderSyncResult(ok=True)

                        if response.status not in (200, 204):
                            body = await response.text()
                            logger.error(
                                f"Vobiz number detach failed for {address}: "
                                f"{response.status} {body}"
                            )
                            return ProviderSyncResult(
                                ok=False,
                                message=f"Vobiz API {response.status}: {body}",
                            )

                    logger.info(
                        f"Vobiz number {normalized_address.canonical} detached "
                        f"from application {self.application_id}"
                    )
                    return ProviderSyncResult(ok=True)

                # https://vobiz.ai/docs/applications/attach-number
                async with session.post(
                    number_endpoint,
                    json={"application_id": str(self.application_id)},
                    headers=headers,
                ) as response:
                    if response.status not in (200, 201, 204):
                        body = await response.text()
                        logger.error(
                            f"Vobiz number attach failed for {address}: "
                            f"{response.status} {body}"
                        )

                        body_lower = body.lower()
                        if response.status == 409 or "already" in body_lower:
                            message = (
                                "Vobiz indicates that this phone number is already "
                                "attached to an application. To enable inbound calls "
                                "in Dograh, review the phone number configuration in "
                                "Vobiz and ensure that the number is attached to the "
                                "Application ID configured in Dograh "
                                f"({self.application_id})."
                            )
                        elif response.status == 404:
                            message = (
                                "Vobiz could not find this phone number or the "
                                "configured Application ID. Confirm that the number "
                                "belongs to this Vobiz account and that Application "
                                f"ID {self.application_id} exists."
                            )
                        elif 400 <= response.status < 500:
                            message = (
                                "Vobiz rejected the phone number attachment "
                                f"(HTTP {response.status}). Review the number in "
                                "Vobiz and ensure it can be attached to Application "
                                f"ID {self.application_id}."
                            )
                        else:
                            message = f"Vobiz API {response.status}: {body}"

                        return ProviderSyncResult(
                            ok=False,
                            message=message,
                        )

                async with session.post(
                    app_endpoint, json=data, headers=headers
                ) as response:
                    if response.status not in (200, 202):
                        body = await response.text()
                        logger.error(
                            f"Vobiz application update failed for "
                            f"{self.application_id}: {response.status} {body}"
                        )
                        return ProviderSyncResult(
                            ok=False,
                            message=f"Vobiz API {response.status}: {body}",
                        )
        except Exception as e:
            logger.error(
                f"Exception syncing Vobiz application {self.application_id} "
                f"for {address}: {e}"
            )
            return ProviderSyncResult(ok=False, message=f"Vobiz sync failed: {e}")

        logger.info(
            f"Vobiz number {normalized_address.canonical} attached to application "
            f"{self.application_id}; answer_url set to {webhook_url}"
        )
        return ProviderSyncResult(ok=True)

    async def validate_phone_number(self, address: str) -> ProviderSyncResult:
        """Verify PSTN ownership through Vobiz's account number inventory."""
        normalized = normalize_telephony_address(address)
        if normalized.address_type != "pstn":
            return ProviderSyncResult(ok=True)
        if not (self.auth_id and self.auth_token):
            raise ProviderPhoneNumberLookupError(
                "Vobiz auth ID and auth token are required to validate "
                "phone-number ownership"
            )

        endpoint = f"{self.base_url}/v1/Account/{self.auth_id}/numbers"
        headers = {
            "X-Auth-ID": self.auth_id,
            "X-Auth-Token": self.auth_token,
            "Content-Type": "application/json",
        }
        page = 1
        per_page = 100
        try:
            async with aiohttp.ClientSession() as session:
                while True:
                    params = {
                        "page": page,
                        "per_page": per_page,
                        "search": normalized.canonical,
                    }
                    async with session.get(
                        endpoint, params=params, headers=headers
                    ) as response:
                        if response.status != 200:
                            body = await response.text()
                            raise ProviderPhoneNumberLookupError(
                                f"Vobiz API {response.status}: {body}",
                                status_code=response.status,
                            )
                        data = await response.json()

                    items = data.get("items") or []
                    for item in items:
                        if item.get("e164") == normalized.canonical:
                            return ProviderSyncResult(ok=True)

                    total = int(data.get("total") or len(items))
                    response_page = int(data.get("page") or page)
                    response_per_page = int(data.get("per_page") or per_page)
                    if not items or response_page * response_per_page >= total:
                        break
                    page = response_page + 1
        except ProviderPhoneNumberLookupError:
            raise
        except Exception as e:
            raise ProviderPhoneNumberLookupError(
                f"Vobiz phone-number lookup failed: {e}"
            ) from e

        return ProviderSyncResult(
            ok=False,
            message=(
                f"Phone number {normalized.canonical} is not owned by this "
                f"Vobiz account ({self.auth_id}). Add it in the Vobiz "
                "console first."
            ),
        )

    async def start_inbound_stream(
        self,
        *,
        websocket_url: str,
        workflow_run_id: int,
        normalized_data,
        backend_endpoint: str,
    ):
        """
        Generate Vobiz XML response for an inbound webhook.

        Note: For hangup callbacks, configure the hangup_url manually in Vobiz dashboard
        to point to: /api/v1/telephony/vobiz/hangup-callback/workflow/{workflow_id}
        """
        from fastapi import Response

        vobiz_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">{websocket_url}</Stream>
</Response>"""

        return Response(content=vobiz_xml, media_type="application/xml")

    @staticmethod
    def generate_error_response(error_type: str, message: str) -> tuple:
        """
        Generate a Vobiz-specific error response.
        """
        from fastapi import Response

        # Vobiz error responses should be valid XML like Plivo
        vobiz_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Speak voice="WOMAN">Sorry, there was an error processing your call. {message}</Speak>
    <Hangup/>
</Response>"""

        return Response(content=vobiz_xml, media_type="application/xml")

    @staticmethod
    def generate_validation_error_response(error_type) -> tuple:
        """
        Generate Vobiz-specific error response for validation failures with organizational debugging info.
        """
        from fastapi import Response

        from api.errors.telephony_errors import TELEPHONY_ERROR_MESSAGES, TelephonyError

        message = TELEPHONY_ERROR_MESSAGES.get(
            error_type, TELEPHONY_ERROR_MESSAGES[TelephonyError.GENERAL_AUTH_FAILED]
        )

        vobiz_xml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Speak voice="WOMAN">{message}</Speak>
    <Hangup/>
</Response>"""

        return Response(content=vobiz_xml_content, media_type="application/xml")

    # ======== CALL TRANSFER METHODS ========

    async def transfer_call(
        self,
        destination: str,
        transfer_id: str,
        conference_name: str,
        timeout: int = 30,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """
        Vobiz provider does not support call transfers.

        Raises:
            NotImplementedError: Vobiz call transfers are yet to be implemented
        """
        raise NotImplementedError("Vobiz provider does not support call transfers")

    def supports_transfers(self) -> bool:
        """
        Vobiz does not support call transfers.

        Returns:
            False - Vobiz provider does not support call transfers
        """
        return False
