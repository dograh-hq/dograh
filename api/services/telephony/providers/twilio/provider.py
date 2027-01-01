"""
Twilio implementation of the TelephonyProvider interface.
"""

import asyncio
import json
import re
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import aiohttp
from fastapi import HTTPException
from loguru import logger
from twilio.request_validator import RequestValidator

from api.enums import TelephonyCallStatus, WorkflowRunMode
from api.errors.failure import redact_failure_message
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
)
from api.services.telephony.providers.twilio.introduction import introduction_urls
from api.services.telephony.providers.twilio.strategies import TwilioHangupStrategy
from api.services.telephony.sip import first_sip_string, normalize_sip_headers
from api.services.telephony.stream_start import (
    StreamStartTimeout,
    end_unstarted_run,
    receive_handshake_frame,
)
from api.utils.common import get_backend_endpoints
from api.utils.telephony_address import normalize_telephony_address

if TYPE_CHECKING:
    from fastapi import WebSocket


class TwilioTransferError(RuntimeError):
    """A Twilio transfer API call failed synchronously.

    Carries the structured Twilio error code so the transfer record can report
    the reason (e.g. invalid number) rather than only a redacted message.
    """

    def __init__(self, message: str, *, telephony_error_code: str | None = None):
        super().__init__(message)
        self.telephony_error_code = telephony_error_code


class TwilioProvider(TelephonyProvider):
    """
    Twilio implementation of TelephonyProvider.
    Accepts configuration and works the same regardless of OSS/SaaS mode.
    """

    SUPPORTS_ATTEMPT_ID = True
    PROVIDER_NAME = WorkflowRunMode.TWILIO.value
    WEBHOOK_ENDPOINT = "twiml"

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize TwilioProvider with configuration.

        Args:
            config: Dictionary containing:
                - account_sid: Twilio Account SID
                - auth_token: Twilio Auth Token
                - from_numbers: List of phone numbers to use
        """
        self.account_sid = config.get("account_sid")
        self.auth_token = config.get("auth_token")
        self.from_numbers = config.get("from_numbers", [])
        self.default_from_number = config.get("default_from_number")

        # Handle both single number (string) and multiple numbers (list)
        if isinstance(self.from_numbers, str):
            self.from_numbers = [self.from_numbers]

        self.base_url = f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}"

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
        Initiate an outbound call via Twilio.
        """
        if not self.validate_config():
            raise ValueError("Twilio provider not properly configured")

        endpoint = f"{self.base_url}/Calls.json"

        from_number = self.select_from_number(from_number)
        logger.info(f"Selected phone number {from_number} for outbound call")
        logger.info(f"Webhook url received - {webhook_url}")

        # Prepare call data
        data = {"To": to_number, "From": from_number, "Url": webhook_url}

        # Add status callback if workflow_run_id provided
        if workflow_run_id:
            backend_endpoint, _ = await get_backend_endpoints()
            callback_url = f"{backend_endpoint}/api/v1/telephony/twilio/status-callback/{workflow_run_id}"
            data.update(
                {
                    "StatusCallback": attempt_callback_url(callback_url, attempt_id),
                    "StatusCallbackEvent": [
                        "initiated",
                        "ringing",
                        "answered",
                        "completed",
                    ],
                    "StatusCallbackMethod": "POST",
                }
            )

        data.update(kwargs)

        # Make the API request
        async with aiohttp.ClientSession() as session:
            auth = aiohttp.BasicAuth(self.account_sid, self.auth_token)
            async with session.post(endpoint, data=data, auth=auth) as response:
                if response.status != 201:
                    error_data = await response.json()
                    raise HTTPException(
                        status_code=response.status, detail=json.dumps(error_data)
                    )

                response_data = await response.json()

                if not isinstance(response_data, dict) or not response_data.get("sid"):
                    raise CallInitiationUncertainError("No call ID returned by Twilio")
                return CallInitiationResult(
                    call_id=response_data["sid"],
                    status=response_data.get("status", "queued"),
                    caller_number=from_number,
                    provider_metadata={"call_id": response_data["sid"]},
                    raw_response=response_data,
                )

    def parse_call_record(self, data: dict) -> CarrierCallRecord:
        return CarrierCallRecord.from_status(
            data.get("sid"), data.get("to"), data.get("status")
        )

    async def get_call_status(self, call_id: str) -> Dict[str, Any]:
        """
        Get the current status of a Twilio call.
        """
        if not self.validate_config():
            raise ValueError("Twilio provider not properly configured")

        endpoint = f"{self.base_url}/Calls/{call_id}.json"

        async with aiohttp.ClientSession() as session:
            auth = aiohttp.BasicAuth(self.account_sid, self.auth_token)
            async with session.get(endpoint, auth=auth) as response:
                if response.status != 200:
                    error_data = await response.json()
                    raise Exception(f"Failed to get call status: {error_data}")

                return await response.json()

    async def get_available_phone_numbers(self) -> List[str]:
        """
        Get list of available Twilio phone numbers.
        """
        return self.from_numbers

    def validate_config(self) -> bool:
        """
        Validate Twilio configuration.
        """
        return bool(self.account_sid and self.auth_token and self.from_numbers)

    async def verify_webhook_signature(
        self, url: str, params: Dict[str, Any], signature: str
    ) -> bool:
        """
        Verify Twilio webhook signature for security.
        """
        if not self.auth_token:
            logger.error("No auth token available for webhook signature verification")
            return False

        validator = RequestValidator(self.auth_token)
        return validator.validate(url, params, signature)

    async def get_webhook_response(
        self, workflow_id: int, organization_id: int, workflow_run_id: int
    ) -> str:
        """
        Generate TwiML response for starting a call session.
        """
        _, wss_backend_endpoint = await get_backend_endpoints()
        ws_url = ws_auth.build_media_ws_url(
            wss_backend_endpoint, workflow_id, organization_id, workflow_run_id
        )

        # <Connect> hands the call to the media stream and blocks until it
        # closes. Twilio then continues with the next verb, so the document must
        # end in <Hangup/> - otherwise the caller stays on a silent open line
        # after the agent ends the call. Transfers are unaffected: they replace
        # this document via a REST TwiML redirect before the stream closes.
        twiml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Connect>
        <Stream url="{ws_url}"></Stream>
    </Connect>
    <Hangup/>
</Response>"""
        # Redacted: the stream URL carries a bearer capability token, and this
        # log line is the one place it would otherwise reach a log sink.
        logger.info(f"Twiml content generated - {ws_auth.redact_token(twiml_content)}")
        return twiml_content

    async def get_call_cost(self, call_id: str) -> Dict[str, Any]:
        """
        Get cost information for a completed Twilio call.

        Args:
            call_id: The Twilio Call SID

        Returns:
            Dict containing cost information
        """
        endpoint = f"{self.base_url}/Calls/{call_id}.json"

        try:
            async with aiohttp.ClientSession() as session:
                auth = aiohttp.BasicAuth(self.account_sid, self.auth_token)
                async with session.get(endpoint, auth=auth) as response:
                    if response.status != 200:
                        error_data = await response.json()
                        logger.error(f"Failed to get Twilio call cost: {error_data}")
                        return {
                            "cost_usd": 0.0,
                            "duration": 0,
                            "status": "error",
                            "error": str(error_data),
                        }

                    call_data = await response.json()

                    # Twilio returns price as a negative string (e.g., "-0.0085")
                    price_str = call_data.get("price", "0")
                    cost_usd = abs(float(price_str)) if price_str else 0.0

                    # Duration is in seconds as a string
                    duration = int(call_data.get("duration", "0"))

                    return {
                        "cost_usd": cost_usd,
                        "duration": duration,
                        "status": call_data.get("status", "unknown"),
                        "price_unit": call_data.get("price_unit", "USD"),
                        "raw_response": call_data,
                    }

        except Exception as e:
            logger.error(f"Exception fetching Twilio call cost: {e}")
            return {"cost_usd": 0.0, "duration": 0, "status": "error", "error": str(e)}

    def parse_status_callback(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parse Twilio status callback data into generic format.
        """
        call_status = data.get("CallStatus", "")
        return {
            "call_id": data.get("CallSid", ""),
            "status": TelephonyCallStatus.from_raw(call_status) or call_status,
            "from_number": data.get("From"),
            "to_number": data.get("To"),
            "direction": data.get("Direction"),
            "duration": data.get("CallDuration") or data.get("Duration"),
            "extra": data,  # Include all original data
        }

    async def handle_websocket(
        self,
        websocket: "WebSocket",
        workflow_id: int,
        organization_id: int,
        workflow_run_id: int,
    ) -> None:
        """
        Handle Twilio-specific WebSocket connection.

        Twilio sends:
        1. "connected" event first
        2. "start" event with streamSid and callSid
        3. Then audio messages
        """
        from api.services.pipecat.run_pipeline import run_pipeline_telephony

        opened_at = time.monotonic()
        try:
            # Wait for "connected" event
            first_msg = await receive_handshake_frame(
                websocket, awaiting="connected", opened_at=opened_at
            )
            msg = json.loads(first_msg)

            if msg.get("event") != "connected":
                logger.error(f"Expected 'connected' event, got: {msg.get('event')}")
                await websocket.close(code=4400, reason="Expected connected event")
                return

            logger.debug(
                f"Twilio WebSocket connected for workflow_run {workflow_run_id}"
            )

            # Wait for "start" event with stream details
            start_msg = await receive_handshake_frame(
                websocket, awaiting="start", opened_at=opened_at
            )
            logger.debug(f"Received start message: {start_msg}")

            start_msg = json.loads(start_msg)
            if start_msg.get("event") != "start":
                logger.error("Expected 'start' event second")
                await websocket.close(code=4400, reason="Expected start event")
                return

            # Extract Twilio-specific identifiers
            try:
                stream_sid = start_msg["start"]["streamSid"]
                call_sid = start_msg["start"]["callSid"]
            except KeyError:
                logger.error("Missing streamSid or callSid in start message")
                await websocket.close(code=4400, reason="Missing stream identifiers")
                return

            await run_pipeline_telephony(
                websocket,
                provider_name=self.PROVIDER_NAME,
                workflow_id=workflow_id,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                call_id=call_sid,
                transport_kwargs={"stream_sid": stream_sid, "call_sid": call_sid},
            )

        except StreamStartTimeout as e:
            await end_unstarted_run(
                websocket,
                workflow_run_id,
                e,
                provider=self.PROVIDER_NAME,
                hang_up=lambda call_sid: TwilioHangupStrategy().execute_hangup(
                    {
                        "call_sid": call_sid,
                        "account_sid": self.account_sid,
                        "auth_token": self.auth_token,
                    }
                ),
            )
        except Exception as e:
            logger.error(f"Error in Twilio WebSocket handler: {e}")
            raise

    # ======== INBOUND CALL METHODS ========

    @classmethod
    def can_handle_webhook(
        cls, webhook_data: Dict[str, Any], headers: Dict[str, str]
    ) -> bool:
        """
        Determine if this provider can handle the incoming webhook.

        Twilio webhooks have specific characteristics:
        - User-Agent: "TwilioProxy/1.1"
        - Headers: "x-twilio-signature", "i-twilio-idempotency-token"
        - Data: CallSid + AccountSid (AC prefix) + ApiVersion
        - AccountSid format: starts with "AC" (not a domain)
        """
        # 1: Check for Twilio-specific User-Agent
        user_agent = headers.get("user-agent", "")
        if "twilioproxy" in user_agent.lower() or user_agent.startswith("TwilioProxy"):
            return True

        # 2: Check for Twilio-specific headers
        twilio_headers = [
            "x-twilio-signature",
            "i-twilio-idempotency-token",
            "x-home-region",
        ]
        if any(header in headers for header in twilio_headers):
            return True

        # 3: Check data structure - CallSid + AccountSid with AC prefix + ApiVersion
        if (
            "CallSid" in webhook_data
            and "AccountSid" in webhook_data
            and "ApiVersion" in webhook_data
        ):
            # Ensure AccountSid looks like Twilio (starts with AC, not a domain)
            account_sid = webhook_data.get("AccountSid", "")
            if account_sid.startswith("AC") and "." not in account_sid:
                return True

        return False

    @staticmethod
    def parse_inbound_webhook(webhook_data: Dict[str, Any]) -> NormalizedInboundData:
        """
        Parse Twilio-specific inbound webhook data into normalized format.
        """
        from_raw = webhook_data.get("From", "")
        to_raw = webhook_data.get("To", "")
        return NormalizedInboundData(
            provider=TwilioProvider.PROVIDER_NAME,
            call_id=webhook_data.get("CallSid", ""),
            from_number=(
                normalize_telephony_address(from_raw).canonical if from_raw else ""
            ),
            to_number=normalize_telephony_address(to_raw).canonical if to_raw else "",
            direction=webhook_data.get("Direction", ""),
            call_status=webhook_data.get("CallStatus", ""),
            account_id=webhook_data.get("AccountSid"),
            from_country=webhook_data.get("FromCountry")
            or webhook_data.get("CallerCountry"),
            to_country=webhook_data.get("ToCountry")
            or webhook_data.get("CalledCountry"),
            raw_data=webhook_data,
            sip_call_id=first_sip_string(webhook_data.get("SipCallId")),
            sip_headers=normalize_sip_headers(
                (key.removeprefix("SipHeader_"), value)
                for key, value in webhook_data.items()
                if isinstance(key, str) and key.startswith("SipHeader_")
            ),
        )

    @staticmethod
    def validate_account_id(config_data: dict, webhook_account_id: str) -> bool:
        """Validate Twilio account_sid from webhook matches configuration"""
        if not webhook_account_id:
            return False

        stored_account_sid = config_data.get("account_sid")
        return stored_account_sid == webhook_account_id

    async def verify_inbound_signature(
        self,
        url: str,
        webhook_data: Dict[str, Any],
        headers: Dict[str, str],
        body: str = "",
    ) -> bool:
        """
        Verify the signature of an inbound Twilio webhook for security.
        Twilio signs requests with the ``X-Twilio-Signature`` header.
        """
        signature = headers.get("x-twilio-signature", "")
        if not signature:
            # Twilio always signs its webhooks; missing header means the
            # request didn't come from Twilio (or was tampered with).
            logger.warning("Inbound Twilio webhook missing X-Twilio-Signature")
            return False
        return await self.verify_webhook_signature(url, webhook_data, signature)

    async def configure_inbound(
        self, address: str, webhook_url: Optional[str]
    ) -> ProviderSyncResult:
        """Set (or clear) the VoiceUrl on Twilio's IncomingPhoneNumber for ``address``.

        Looks up the number's SID by E.164 then POSTs the update. Non-PSTN
        addresses (SIP URIs, extensions) are skipped — Twilio's
        IncomingPhoneNumbers resource only covers PSTN numbers.
        """
        if not (self.account_sid and self.auth_token):
            return ProviderSyncResult(
                ok=False, message="Twilio provider not properly configured"
            )

        normalized = normalize_telephony_address(address)
        if normalized.address_type != "pstn":
            # Nothing to do on Twilio's side for SIP URIs/extensions.
            return ProviderSyncResult(ok=True)

        e164 = normalized.canonical
        try:
            sid = await self._lookup_incoming_number_sid(e164)
        except Exception as e:
            logger.error(f"Failed to look up Twilio number {e164}: {e}")
            return ProviderSyncResult(ok=False, message=f"Twilio lookup failed: {e}")

        if not sid and webhook_url is None:
            logger.info(
                f"Twilio number {e164} is already detached or absent from "
                f"account {self.account_sid}"
            )
            return ProviderSyncResult(ok=True)

        if not sid:
            return ProviderSyncResult(
                ok=False,
                message=(
                    f"Phone number {e164} is not owned by this Twilio account "
                    f"({self.account_sid}). Add it in the Twilio console first."
                ),
            )

        endpoint = f"{self.base_url}/IncomingPhoneNumbers/{sid}.json"
        if webhook_url:
            data = {
                "VoiceUrl": webhook_url,
                "VoiceMethod": "POST",
            }
        else:
            # Clearing — Twilio treats empty string as "unset".
            data = {
                "VoiceUrl": "",
            }

        try:
            async with aiohttp.ClientSession() as session:
                auth = aiohttp.BasicAuth(self.account_sid, self.auth_token)
                async with session.post(endpoint, data=data, auth=auth) as response:
                    if response.status not in (200, 201):
                        body = await response.text()
                        logger.error(
                            f"Twilio VoiceUrl update failed for {e164} "
                            f"(sid={sid}): {response.status} {body}"
                        )
                        return ProviderSyncResult(
                            ok=False,
                            message=f"Twilio API {response.status}: {body}",
                        )
        except Exception as e:
            logger.error(f"Exception updating Twilio VoiceUrl for {e164}: {e}")
            return ProviderSyncResult(ok=False, message=f"Twilio update failed: {e}")

        action = "set" if webhook_url else "cleared"
        logger.info(f"Twilio VoiceUrl {action} for {e164} (sid={sid})")
        return ProviderSyncResult(ok=True)

    async def validate_phone_number(self, address: str) -> ProviderSyncResult:
        """Verify PSTN ownership through Twilio's IncomingPhoneNumbers list."""
        normalized = normalize_telephony_address(address)
        if normalized.address_type != "pstn":
            return ProviderSyncResult(ok=True)
        if not (self.account_sid and self.auth_token):
            raise ProviderPhoneNumberLookupError(
                "Twilio account SID and auth token are required to validate "
                "phone-number ownership"
            )

        try:
            sid = await self._lookup_incoming_number_sid(normalized.canonical)
        except ProviderPhoneNumberLookupError:
            # Already carries the provider's status; re-wrapping would drop it.
            raise
        except Exception as e:
            raise ProviderPhoneNumberLookupError(
                f"Twilio phone-number lookup failed: {e}"
            ) from e

        if sid:
            return ProviderSyncResult(ok=True)
        return ProviderSyncResult(
            ok=False,
            message=(
                f"Phone number {normalized.canonical} is not owned by this "
                f"Twilio account ({self.account_sid}). Add it in the Twilio "
                "console first."
            ),
        )

    async def _lookup_incoming_number_sid(self, e164: str) -> Optional[str]:
        """Return the Twilio SID of the IncomingPhoneNumber matching ``e164``."""
        endpoint = f"{self.base_url}/IncomingPhoneNumbers.json"
        params = {"PhoneNumber": e164}
        async with aiohttp.ClientSession() as session:
            auth = aiohttp.BasicAuth(self.account_sid, self.auth_token)
            async with session.get(endpoint, params=params, auth=auth) as response:
                if response.status != 200:
                    body = await response.text()
                    raise ProviderPhoneNumberLookupError(
                        f"Twilio API {response.status}: {body}",
                        status_code=response.status,
                    )
                data = await response.json()
        numbers = data.get("incoming_phone_numbers") or []
        for number in numbers:
            if number.get("phone_number") == e164:
                return number.get("sid")
        return None

    async def start_inbound_stream(
        self,
        *,
        websocket_url: str,
        workflow_run_id: int,
        normalized_data,
        backend_endpoint: str,
    ):
        """
        Generate TwiML response for an inbound Twilio webhook.

        Uses the same StatusCallback URL pattern as outbound calls for consistency.
        """
        from fastapi import Response

        # Generate StatusCallback URL using same pattern as outbound calls
        status_callback_attr = ""
        if workflow_run_id:
            status_callback_url = f"{backend_endpoint}/api/v1/telephony/twilio/status-callback/{workflow_run_id}"
            status_callback_attr = f' statusCallback="{status_callback_url}"'

        # <Connect> hands the call to the media stream and blocks until it
        # closes. Twilio then continues with the next verb, so the document must
        # end in <Hangup/> - otherwise the caller stays on a silent open line
        # after the agent ends the call. Transfers are unaffected: they replace
        # this document via a REST TwiML redirect before the stream closes.
        twiml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Connect>
        <Stream url="{websocket_url}"{status_callback_attr}></Stream>
    </Connect>
    <Hangup/>
</Response>"""

        return Response(content=twiml_content, media_type="application/xml")

    @staticmethod
    def generate_error_response(error_type: str, message: str) -> tuple:
        """
        Generate a Twilio-specific error response.
        """
        from fastapi import Response

        twiml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="alice">Sorry, there was an error processing your call. {message}</Say>
    <Hangup/>
</Response>"""

        return Response(content=twiml_content, media_type="application/xml")

    @staticmethod
    def generate_validation_error_response(error_type) -> tuple:
        """
        Generate Twilio-specific error response for validation failures with organizational debugging info.
        """
        from fastapi import Response

        from api.errors.telephony_errors import TELEPHONY_ERROR_MESSAGES, TelephonyError

        message = TELEPHONY_ERROR_MESSAGES.get(
            error_type, TELEPHONY_ERROR_MESSAGES[TelephonyError.GENERAL_AUTH_FAILED]
        )

        twiml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="alice">{message}</Say>
    <Hangup/>
</Response>"""

        return Response(content=twiml_content, media_type="application/xml")

    # ======== CALL TRANSFER METHODS ========

    async def _get_transfer_caller_number(self, transfer_id: str) -> str | None:
        """Look up the inbound caller using this call's Twilio account credentials."""
        from api.services.telephony.call_transfer_manager import (
            get_call_transfer_manager,
        )

        try:
            # Bound the entire lookup, including Redis, so caller ID cannot leave
            # a transfer waiting indefinitely before the destination is dialled.
            async with asyncio.timeout(5):
                manager = await get_call_transfer_manager()
                transfer = await manager.get_transfer_context(transfer_id)
                if not transfer or not transfer.original_call_sid:
                    return None

                async with (
                    aiohttp.ClientSession() as session,
                    session.get(
                        f"{self.base_url}/Calls/{transfer.original_call_sid}.json",
                        auth=aiohttp.BasicAuth(self.account_sid, self.auth_token),
                    ) as response,
                ):
                    if response.status != 200:
                        return None
                    call = await response.json()

                # An outbound call's From is our own number, not the customer.
                if not isinstance(call, dict) or call.get("direction") != "inbound":
                    return None
                number = call.get("from")
                # Preserve anonymous/withheld caller IDs by using our number.
                if isinstance(number, str) and re.fullmatch(
                    r"\+[1-9][0-9]{7,14}", number
                ):
                    return number
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            logger.warning(
                "Twilio transfer caller lookup failed error={}", type(error).__name__
            )
        return None

    async def transfer_call(
        self,
        destination: str,
        transfer_id: str,
        conference_name: str,
        timeout: int = 30,
        introduction_audio_url: str | None = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """
        Initiate a call transfer via Twilio.

        Uses inline TwiML to put the destination into a conference when they answer,
        and a status callback to track the transfer outcome.

        Args:
            destination: The destination phone number (E.164 format) or SIP URI
            transfer_id: Unique identifier for tracking this transfer
            conference_name: Name of the conference to join the destination into
            timeout: Transfer timeout in seconds
            **kwargs: Additional Twilio-specific parameters

        Returns:
            Dict containing transfer result information

        Raises:
            ValueError: If provider configuration is invalid
            Exception: If Twilio API call fails
        """
        if not self.validate_config():
            raise ValueError("Twilio provider not properly configured")

        account_number = self.select_from_number()

        backend_endpoint, _ = await get_backend_endpoints()

        status_callback_url = (
            f"{backend_endpoint}/api/v1/telephony/transfer-result/{transfer_id}"
        )

        # Inline TwiML: when the destination answers, put them into the conference
        twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>You have answered a transfer call. Connecting you now.</Say>
    <Dial>
        <Conference endConferenceOnExit="true">{conference_name}</Conference>
    </Dial>
</Response>"""

        # Prepare Twilio API call data
        endpoint = f"{self.base_url}/Calls.json"
        data = {
            "To": destination,
            "From": account_number,
            "Timeout": timeout,
            "Twiml": twiml,
            "StatusCallback": status_callback_url,
            "StatusCallbackEvent": [
                "answered",
                "no-answer",
                "busy",
                "failed",
                "completed",
            ],
            "StatusCallbackMethod": "POST",
        }

        if introduction_audio_url:
            # URL-based TwiML permits a fallback that skips a failed download.
            data.pop("Twiml")
            data.update(introduction_urls(backend_endpoint, transfer_id))
            data["StatusCallback"] = (
                f"{backend_endpoint}/api/v1/telephony/twilio/transfer-status/{transfer_id}"
            )
            data["StatusCallbackEvent"] = ["answered", "completed"]

        # Add any additional kwargs
        data.update(kwargs)

        caller_number = None
        # SIP From is the username presented to the receiving PBX:
        # https://www.twilio.com/docs/voice/api/sip-making-calls#post-parameters
        if "From" not in kwargs and str(data["To"]).lower().startswith("sip:"):
            caller_number = await self._get_transfer_caller_number(transfer_id)
            if caller_number:
                data["From"] = caller_number

        logger.debug("Dialing Twilio transfer {}", transfer_id)
        async with aiohttp.ClientSession() as session:
            auth = aiohttp.BasicAuth(self.account_sid, self.auth_token)
            for attempt in range(2):
                async with session.post(endpoint, data=data, auth=auth) as response:
                    response_status = response.status
                    response_text = await response.text()

                    logger.info(
                        f"Twilio transfer API response status: {response_status}"
                    )
                    if response_status in [200, 201]:
                        response_data = await response.json()
                        return {
                            "call_sid": response_data.get("sid"),
                            "status": response_data.get("status", "queued"),
                            "provider": self.PROVIDER_NAME,
                            "from_number": data["From"],
                            "to_number": data["To"],
                            "raw_response": response_data,
                        }

                error_detail = response_text
                try:
                    error_data = json.loads(response_text)
                except ValueError:
                    error_data = {}
                else:
                    error_detail = (
                        error_data.get("message")
                        if isinstance(error_data, dict)
                        else None
                    )
                error_code = (
                    error_data.get("code") if isinstance(error_data, dict) else None
                )
                # Twilio codes are JSON integers. Reject other types before
                # retry classification, logging, or exposing the exception to
                # the voice agent; bool is not a valid code either.
                if not isinstance(error_code, int) or isinstance(error_code, bool):
                    error_code = None
                # 21210: unverified From; 21212: invalid From. Retry only an
                # explicit caller-ID rejection, never an ambiguous create failure
                # (e.g. a timeout or 5xx that might already have placed the call).
                # https://www.twilio.com/docs/api/errors/21210
                # https://www.twilio.com/docs/api/errors/21212
                if (
                    attempt == 0
                    and caller_number
                    and data["From"] != account_number
                    and response_status in (400, 403)
                    and error_code in (21210, 21212)
                ):
                    logger.warning(
                        "Twilio rejected transfer caller ID code={}; retrying with account number",
                        error_code,
                    )
                    data["From"] = account_number
                    continue
                # The workflow exposes exception text to the voice agent. Keep
                # the provider's explanation in server logs only, redacting
                # credentials and call addresses before truncating the message.
                if isinstance(error_detail, str):
                    for value in (
                        self.auth_token,
                        self.account_sid,
                        account_number,
                        caller_number,
                        data["From"],
                        data["To"],
                    ):
                        if isinstance(value, str) and value:
                            error_detail = error_detail.replace(value, "[REDACTED]")
                    error_detail = redact_failure_message(error_detail)
                    error_detail = re.sub(r"[\x00-\x1f\x7f]", " ", error_detail)
                    error_detail = " ".join(error_detail.split())[:500]
                else:
                    error_detail = None
                logger.error(
                    "Twilio transfer {} failed status={} code={} detail={}",
                    transfer_id,
                    response_status,
                    error_code,
                    error_detail or "No provider error explanation",
                )
                # Carry the structured code so the transfer record can surface
                # the reason (e.g. invalid number) rather than only a message.
                raise TwilioTransferError(
                    f"Twilio API call failed with status {response_status}: code={error_code}",
                    telephony_error_code=(
                        str(error_code) if error_code is not None else None
                    ),
                )

    async def end_transfer_leg(self, call_sid: str) -> None:
        """Best-effort cleanup when the other party hangs up during introduction."""
        try:
            async with (
                aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=5)
                ) as session,
                session.post(
                    f"{self.base_url}/Calls/{call_sid}.json",
                    data={"Status": "completed"},
                    auth=aiohttp.BasicAuth(self.account_sid, self.auth_token),
                ) as response,
            ):
                if response.status not in (200, 404):
                    logger.warning(
                        "Twilio transfer cleanup returned {}", response.status
                    )
        except (aiohttp.ClientError, TimeoutError) as error:
            logger.warning(
                "Twilio transfer cleanup failed error={}", type(error).__name__
            )

    def supports_transfer_introduction(self) -> bool:
        return True

    def supports_transfers(self) -> bool:
        """
        Twilio supports call transfers.

        Returns:
            True - Twilio provider supports call transfers
        """
        return True
