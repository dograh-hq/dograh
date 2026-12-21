"""
MPS Service Key HTTP Client
This client communicates with the Model Proxy Service (MPS) for service key
management and managed model requests.
Service keys are stored and managed entirely in MPS, not in the local database.
"""

import uuid
from datetime import datetime
from typing import List, Optional
from urllib.parse import quote

import httpx
from fastapi import HTTPException
from loguru import logger
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from api.constants import (
    DEPLOYMENT_MODE,
    DOGRAH_DEPLOYMENT_ID,
    DOGRAH_MPS_SECRET_KEY,
    MPS_API_URL,
)
from api.db import db_client
from api.enums import OrganizationConfigurationKey
from api.errors.failure import ErrorSource, classify_exception, log_failure
from api.errors.mps import MPSRequestRejectedError, MPSUnavailableError

_INVALID_SERVICE_KEY_STATUSES = frozenset({401, 403})


def _log_mps_dependency_failure(
    error: BaseException,
    *,
    operation: str,
    organization_id: int | None = None,
    **context: object,
) -> None:
    """Emit the single classified record for an MPS dependency failure."""

    log_failure(
        classify_exception(
            error,
            source=ErrorSource.PLATFORM,
            provider="dograh",
            error_owner="operator",
        ),
        organization_id=organization_id,
        operation=operation,
        **context,
    )


class MPSServiceKeyClient:
    """HTTP client for service keys and managed model requests via MPS API."""

    def __init__(self):
        self.base_url = MPS_API_URL
        self.timeout = httpx.Timeout(10.0)
        # organization id -> Stack team id. Provider ids never change, so the
        # lookup is cached for the life of the process.
        self._stack_team_ids: dict[int, str] = {}

    async def _stack_team_id(self, organization_id: Optional[int]) -> Optional[str]:
        """The organization's Stack team id, which is how MPS keys accounts.

        The same team id names the organization in every dograh deployment,
        so MPS sees one account for it wherever it reports from. OSS requests
        do not assert a team. Hosted requests must have a valid Stack team.
        """
        if DEPLOYMENT_MODE == "oss":
            return None
        if organization_id is None:
            raise HTTPException(status_code=400, detail="No organization selected")
        if organization_id in self._stack_team_ids:
            return self._stack_team_ids[organization_id]

        organization = await db_client.get_organization_by_id(organization_id)
        if organization is None:
            raise HTTPException(status_code=404, detail="Organization not found")
        provider_id = getattr(organization, "provider_id", None)
        stack_team_id: Optional[str] = None
        if isinstance(provider_id, str):
            try:
                stack_team_id = str(uuid.UUID(provider_id))
            except ValueError:
                stack_team_id = None
        if stack_team_id is None:
            raise HTTPException(
                status_code=400,
                detail="Organization is missing a valid Stack team ID",
            )
        self._stack_team_ids[organization_id] = stack_team_id
        return stack_team_id

    def _get_headers(
        self,
        created_by: Optional[str] = None,
        *,
        stack_team_id: Optional[str] = None,
    ) -> dict:
        """
        Get headers for MPS API requests.

        Hosted deployments authenticate with the shared secret and name the
        tenant by Stack team id (``X-Stack-Team-Id``). The
        acting user travels as ``X-Created-By`` so MPS can attribute the
        sign-up grant of a first-seen team to a person. OSS installs send
        only ``X-Created-By``.
        """
        headers = {"Content-Type": "application/json"}

        # Add authentication for non-OSS mode
        if DEPLOYMENT_MODE != "oss":
            if DOGRAH_MPS_SECRET_KEY:
                headers["X-Secret-Key"] = DOGRAH_MPS_SECRET_KEY
            if stack_team_id:
                headers["X-Stack-Team-Id"] = stack_team_id
            if created_by:
                headers["X-Created-By"] = created_by
        else:
            # OSS mode
            if created_by:
                headers["X-Created-By"] = created_by

        return headers

    async def _tenant_headers(
        self,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> dict:
        """Use Stack team identity for hosted requests and OSS owner headers."""
        return self._get_headers(
            created_by=created_by,
            stack_team_id=await self._stack_team_id(organization_id),
        )

    async def _billing_url(self, organization_id: int) -> str:
        """Base URL of the organization's MPS billing account."""
        stack_team_id = await self._stack_team_id(organization_id)
        if not stack_team_id:
            raise HTTPException(
                status_code=400, detail="Hosted billing requires a Stack team"
            )
        return f"{self.base_url}/api/v1/billing/teams/{stack_team_id}"

    async def claim_signup_grant(
        self, *, organization_id: int, created_by: str
    ) -> dict:
        """Called after Dograh authenticates the Stack user and selected team."""
        team_id = await self._stack_team_id(organization_id)
        if DEPLOYMENT_MODE == "oss" or not team_id or not DOGRAH_MPS_SECRET_KEY:
            raise ValueError("Signup grants require a hosted Stack team")
        from api.services.account_policy import signup_signals

        headers = self._get_headers(created_by=created_by, stack_team_id=team_id)
        if DEPLOYMENT_MODE == "saas":
            for name, value in signup_signals(created_by).items():
                headers[f"X-Signup-{name}"] = value
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/billing/teams/{team_id}/signup-grant",
                headers=headers,
            )
            response.raise_for_status()
            return response.json()

    async def _runtime_service_key(self, organization_id: Optional[int]) -> str:
        if organization_id is None:
            raise HTTPException(status_code=400, detail="No organization selected")
        service_key = await self.find_runtime_service_key(organization_id)
        if service_key:
            return service_key
        raise HTTPException(
            status_code=400,
            detail=(
                "Connect your Dograh account on the Models page, or add a Dograh "
                "provider with a service key, to use this feature"
            ),
        )

    async def find_connected_account(self, organization_id: int) -> dict | None:
        """The Dograh account a self-hosted workspace connected, with its key.

        Recorded by the connect flow and independent of the provider
        connections, whose keys decide what a call is charged to.
        """
        key = OrganizationConfigurationKey.DOGRAH_CONNECTED_ACCOUNT.value
        state = await db_client.get_configuration_values(organization_id, [key])
        account = state.get(key)
        if isinstance(account, dict) and account.get("service_key"):
            return account
        return None

    async def find_billing_service_key(self, organization_id: int) -> str | None:
        """The key whose account the billing page shows and tops up.

        The connected account when there is one; workspaces that only ever
        pasted a key fall back to the key their Dograh features run on.
        """
        account = await self.find_connected_account(organization_id)
        if account:
            return account["service_key"]
        return await self.find_runtime_service_key(organization_id)

    async def find_runtime_service_key(self, organization_id: int) -> str | None:
        """The Dograh key the organization's Dograh features run on, if any."""
        # Imported here because configuration resolution itself uses this client.
        from api.services.configuration.ai_model_configuration import (
            get_resolved_ai_model_configuration,
        )
        from api.services.managed_model_services import get_dograh_service_api_key

        resolved = await get_resolved_ai_model_configuration(
            organization_id=organization_id
        )
        service_key = get_dograh_service_api_key(resolved.effective)
        if service_key:
            return service_key

        # Utility calls still use Dograh when the default models use other
        # providers. Reuse an existing active connection without minting a key.
        # The catalog is scoped to this organization and ordered oldest first,
        # so the original managed connection wins when none is selected.
        connections = await db_client.list_provider_connections(
            organization_id, active_only=True
        )
        for connection in connections:
            if connection.provider != "dograh":
                continue
            keys = connection.credentials.get("api_key")
            if isinstance(keys, str) and keys.strip():
                return keys
            if isinstance(keys, list):
                for key in keys:
                    if isinstance(key, str) and key.strip():
                        return key
        return None

    async def create_service_key(
        self,
        name: str,
        organization_id: Optional[int] = None,
        created_by: str = None,
        expires_in_days: int = 90,
        description: Optional[str] = None,
    ) -> dict:
        """
        Create a new service key via MPS API.

        Hosted requests issue account-backed keys. OSS requests retain
        anonymous per-key trials until the replacement OSS release ships.
        """
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            request_body = {
                "name": name,
                "description": description or f"Service key: {name}",
                "expires_in_days": expires_in_days,
                "created_by": created_by,
            }

            # Hosted keys belong to the organization's tenant account.
            stack_team_id = await self._stack_team_id(organization_id)
            if stack_team_id:
                request_body["stack_team_id"] = stack_team_id

            response = await client.post(
                f"{self.base_url}/api/v1/service-keys/",
                json=request_body,
                headers=self._get_headers(
                    created_by=created_by, stack_team_id=stack_team_id
                ),
            )

            if response.status_code == 200:
                data = response.json()
                # Transform the response to match our expected format
                return {
                    "id": data.get("id"),
                    "name": data.get("name") or name,
                    "service_key": data.get("service_key"),
                    "key_prefix": data.get("key_prefix")
                    or (
                        data.get("service_key", "")[:8]
                        if data.get("service_key")
                        else ""
                    ),
                    "expires_at": data.get("expires_at"),
                    "created_at": data.get("created_at"),
                    "is_active": data.get("is_active", True),
                    "created_by": data.get("created_by"),
                }
            else:
                raise httpx.HTTPStatusError(
                    f"Failed to create service key: {response.text}",
                    request=response.request,
                    response=response,
                )

    async def _ensure_managed_provisioning(
        self,
        path: str,
        *,
        operation: str,
        required: set[str],
        organization_id: Optional[int],
        created_by: str,
    ) -> dict:
        """PUT one of MPS's idempotent ``.../self`` provisioning endpoints.

        Every managed telephony provider follows the same contract: the caller
        names the owner (Stack team when hosted, ``created_by`` on OSS), MPS
        creates or returns that owner's tenant credentials, and a 200 without
        them is as unusable as an error.
        """
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.put(
                f"{self.base_url}{path}",
                headers=await self._tenant_headers(organization_id, created_by),
            )

            if response.status_code == 200:
                data = response.json()
                if not isinstance(data, dict) or not required.issubset(data):
                    raise MPSUnavailableError(operation)
                return data

            raise MPSUnavailableError(operation, status_code=response.status_code)

    async def ensure_cloudonix_domain(
        self,
        *,
        organization_id: Optional[int],
        created_by: str,
    ) -> dict:
        """Create or return the Cloudonix domain for the deployment owner.

        OSS allocations are scoped by ``created_by``. Hosted allocations are
        scoped by ``organization_id`` and authenticated with the Dograh/MPS
        control-plane secret. No model-service key participates in ownership.
        """
        return await self._ensure_managed_provisioning(
            "/api/v1/cloudonix/domains/self",
            operation="ensure_cloudonix_domain",
            required={"provisioning_id", "domain_name", "domain_uuid", "bearer_token"},
            organization_id=organization_id,
            created_by=created_by,
        )

    async def ensure_plivo_subaccount(
        self,
        *,
        organization_id: Optional[int],
        created_by: str,
    ) -> dict:
        """Create or return the organization's Plivo subaccount.

        Hosted only: MPS holds the main Plivo account for this deployment and
        returns the subaccount's own credentials, which are all Dograh sees.
        """
        return await self._ensure_managed_provisioning(
            "/api/v1/plivo/subaccounts/self",
            operation="ensure_plivo_subaccount",
            required={"provisioning_id", "auth_id", "auth_token"},
            organization_id=organization_id,
            created_by=created_by,
        )

    # Statuses on which MPS's managed telephony routes refuse for a reason the
    # customer can act on, with a customer-facing message. Anything else (auth,
    # outages) is Dograh's problem and surfaces as ``MPSUnavailableError``.
    _CUSTOMER_REFUSAL_STATUSES = frozenset({400, 402, 404, 409})

    async def _managed_telephony_request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        organization_id: int,
        created_by: str,
        params: dict | None = None,
        json: dict | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> dict:
        """Call one of MPS's managed telephony routes for an organization."""
        try:
            async with httpx.AsyncClient(timeout=timeout or self.timeout) as client:
                response = await client.request(
                    method,
                    f"{self.base_url}{path}",
                    headers=await self._tenant_headers(organization_id, created_by),
                    params=params,
                    json=json,
                )
        except httpx.RequestError as exc:
            _log_mps_dependency_failure(
                exc, operation=operation, organization_id=organization_id
            )
            raise MPSUnavailableError(operation) from exc

        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code in (200, 201) and isinstance(data, dict):
            return data

        if response.status_code in self._CUSTOMER_REFUSAL_STATUSES:
            detail = data.get("detail") if isinstance(data, dict) else None
            if isinstance(detail, dict) and isinstance(detail.get("message"), str):
                raise MPSRequestRejectedError(
                    operation,
                    status_code=response.status_code,
                    code=str(detail.get("error") or "rejected"),
                    message=detail["message"],
                )
        failure = MPSUnavailableError(operation, status_code=response.status_code)
        _log_mps_dependency_failure(
            failure, operation=operation, organization_id=organization_id
        )
        raise failure

    async def search_managed_numbers(
        self,
        provider: str,
        *,
        organization_id: int,
        created_by: str,
        country_iso: str,
        number_type: str,
        pattern: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Numbers the organization could rent from MPS, each with its price."""
        params = {
            "country_iso": country_iso,
            "number_type": number_type,
            "limit": limit,
        }
        if pattern:
            params["pattern"] = pattern
        data = await self._managed_telephony_request(
            "GET",
            f"/api/v1/telephony/{provider}/numbers/available",
            operation="search_managed_numbers",
            organization_id=organization_id,
            created_by=created_by,
            params=params,
        )
        numbers = data.get("numbers")
        if not isinstance(numbers, list):
            raise MPSUnavailableError("search_managed_numbers")
        return numbers

    async def buy_managed_number(
        self,
        provider: str,
        *,
        organization_id: int,
        created_by: str,
        number: str,
        idempotency_key: str,
        params: dict,
    ) -> dict:
        """Rent a number; replaying ``idempotency_key`` returns the same rental."""
        rental = await self._managed_telephony_request(
            "POST",
            f"/api/v1/telephony/{provider}/numbers",
            operation="buy_managed_number",
            organization_id=organization_id,
            created_by=created_by,
            json={
                "number": number,
                "idempotency_key": idempotency_key,
                "params": params,
            },
            # MPS calls the provider to buy and then to read the number back.
            # Timing out early is the costly mistake: the customer sees an
            # error for a number that was bought (a retry with the same key
            # recovers it, but only if they retry).
            timeout=httpx.Timeout(30.0),
        )
        if not all(rental.get(key) for key in ("rental_id", "number", "status")):
            raise MPSUnavailableError("buy_managed_number")
        return rental

    async def settle_managed_call(
        self,
        provider: str,
        organization_id: int,
        call_id: str,
        workflow_run_id: int | None = None,
    ):
        result = await self._managed_telephony_request(
            "POST",
            f"/api/v1/telephony/{provider}/calls/{call_id}/settle",
            operation="settle_managed_call",
            params={"workflow_run_id": workflow_run_id}
            if workflow_run_id is not None
            else None,
            organization_id=organization_id,
            created_by=None,
            timeout=httpx.Timeout(25.0),
        )
        if result.get("status") != "settled":
            raise MPSUnavailableError("settle_managed_call")

    async def managed_rental_page(self, provider, organization_id, after_id=0):
        return await self._managed_telephony_request(
            "GET",
            f"/api/v1/telephony/{provider}/numbers",
            operation="sync_managed_numbers",
            organization_id=organization_id,
            created_by=None,
            params={"after_id": after_id},
        )

    async def release_managed_number(
        self,
        provider: str,
        *,
        organization_id: int,
        created_by: str,
        rental_id: str,
    ) -> dict:
        """Give a rented number back. Irreversible; MPS makes it idempotent."""
        return await self._managed_telephony_request(
            "DELETE",
            f"/api/v1/telephony/{provider}/numbers/{rental_id}",
            operation="release_managed_number",
            organization_id=organization_id,
            created_by=created_by,
        )

    async def get_service_keys(
        self,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
        include_archived: bool = False,
    ) -> List[dict]:
        """
        Get service keys from MPS.

        For OSS mode: Use created_by to filter keys
        For authenticated mode: Resolve the organization's Stack team to filter keys
        """
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            params = {}
            stack_team_id = await self._stack_team_id(organization_id)

            if DEPLOYMENT_MODE == "oss":
                # In OSS mode, filter by created_by
                if created_by:
                    params["created_by"] = created_by
            elif stack_team_id:
                params["stack_team_id"] = stack_team_id

            if include_archived:
                params["include_archived"] = "true"

            response = await client.get(
                f"{self.base_url}/api/v1/service-keys/",
                params=params,
                headers=self._get_headers(
                    created_by=created_by, stack_team_id=stack_team_id
                ),
            )

            if response.status_code == 200:
                keys = response.json()
                # Transform the response to match our expected format
                return [
                    {
                        "id": key.get("id"),
                        "name": key.get("name"),
                        "key_prefix": key.get("key_prefix", ""),
                        "is_active": key.get("is_active", True),
                        "created_at": key.get("created_at"),
                        "last_used_at": key.get("last_used_at"),
                        "expires_at": key.get("expires_at"),
                        "archived_at": key.get("archived_at"),
                        "created_by": key.get("created_by"),
                    }
                    for key in keys
                ]
            else:
                logger.error(
                    f"Failed to get service keys: {response.status_code} - {response.text}"
                )
                return []

    async def get_service_key_by_id(
        self,
        key_id: int,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> Optional[dict]:
        """Get a specific service key by ID."""
        stack_team_id = await self._stack_team_id(organization_id)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(
                f"{self.base_url}/api/v1/service-keys/{key_id}",
                headers=self._get_headers(
                    created_by=created_by, stack_team_id=stack_team_id
                ),
            )

            if response.status_code == 200:
                key = response.json()

                # Validate ownership for OSS mode
                if DEPLOYMENT_MODE == "oss" and created_by:
                    if key.get("created_by") != created_by:
                        logger.warning(
                            f"Access denied: User {created_by} tried to access key created by {key.get('created_by')}"
                        )
                        return None

                # Validate the tenant for authenticated mode
                if DEPLOYMENT_MODE != "oss" and stack_team_id:
                    if key.get("stack_team_id") != stack_team_id:
                        logger.warning(
                            f"Access denied: Team {stack_team_id} tried to access key of team {key.get('stack_team_id')}"
                        )
                        return None

                return {
                    "id": key.get("id"),
                    "name": key.get("name"),
                    "key_prefix": key.get("key_prefix", ""),
                    "is_active": key.get("is_active", True),
                    "created_at": key.get("created_at"),
                    "last_used_at": key.get("last_used_at"),
                    "expires_at": key.get("expires_at"),
                    "archived_at": key.get("archived_at"),
                    "created_by": key.get("created_by"),
                }
            else:
                return None

    async def archive_service_key(
        self,
        key_id: int,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> bool:
        """
        Archive (soft delete) a service key.

        For OSS mode: Validates that created_by matches the key creator
        For authenticated mode: Validates the Stack team matches
        """
        # First, verify ownership
        key = await self.get_service_key_by_id(key_id, organization_id, created_by)
        if not key:
            logger.error(f"Service key {key_id} not found or access denied")
            return False

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.delete(
                f"{self.base_url}/api/v1/service-keys/{key_id}",
                headers=await self._tenant_headers(organization_id, created_by),
            )

            if response.status_code in [200, 204]:
                return True
            else:
                logger.error(
                    f"Failed to archive service key: {response.status_code} - {response.text}"
                )
                return False

    async def check_service_key_usage(self, service_key: str) -> dict:
        """
        Check the usage and quota of a service key.

        Args:
            service_key: The service key to check usage for

        Returns:
            Dictionary containing:
            - total_credits_used: Total credits consumed
            - remaining_credits: Credits remaining in quota

        Raises:
            HTTPException: If the API call fails
        """
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(
                f"{self.base_url}/api/v1/service-keys/usage/self",
                headers={
                    "Authorization": f"Bearer {service_key}",
                    "Content-Type": "application/json",
                },
            )

            if response.status_code == 200:
                data = response.json()
                return {
                    "total_credits_used": data.get("total_credits_used", 0.0),
                    "remaining_credits": data.get("remaining_credits", 0.0),
                }
            else:
                logger.warning(
                    f"Failed to check service key usage: {response.status_code} - {response.text}"
                )
                raise httpx.HTTPStatusError(
                    f"Failed to check service key usage: {response.text}",
                    request=response.request,
                    response=response,
                )

    async def get_usage_by_created_by(self, created_by: str) -> dict:
        """
        Get aggregated usage for all service keys created by a user (OSS mode).

        Args:
            created_by: The user's provider ID

        Returns:
            Dictionary containing total_credits_used and remaining_credits
        """
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/service-keys/usage/created-by",
                json={"created_by": created_by},
                headers=self._get_headers(created_by=created_by),
            )

            if response.status_code == 200:
                data = response.json()
                return {
                    "total_credits_used": data.get("total_credits_used", 0.0),
                    "remaining_credits": data.get("remaining_credits", 0.0),
                }
            else:
                logger.error(
                    f"Failed to get usage by created_by: {response.status_code} - {response.text}"
                )
                raise httpx.HTTPStatusError(
                    f"Failed to get usage by created_by: {response.text}",
                    request=response.request,
                    response=response,
                )

    async def create_service_key_purchase_url(self, organization_id: int) -> dict:
        """Create deposit-only checkout for the workspace's billing account."""
        key = await self.find_billing_service_key(organization_id)
        if not key:
            key = await self._runtime_service_key(organization_id)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/billing/checkout-sessions/self",
                headers={"Authorization": f"Bearer {key}"},
            )
            response.raise_for_status()
            return response.json()

    async def create_credit_purchase_url(
        self,
        organization_id: int,
        created_by: Optional[str] = None,
        return_url: Optional[str] = None,
        billing_details: Optional[dict] = None,
    ) -> dict:
        """Create a short-lived MPS checkout URL for adding organization credits."""
        payload = {
            "created_by": created_by,
            "return_url": return_url,
            "billing_details": billing_details or {},
        }

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{await self._billing_url(organization_id)}/checkout-sessions",
                json=payload,
                headers=await self._tenant_headers(
                    organization_id=organization_id,
                    created_by=created_by,
                ),
            )

            if response.status_code == 200:
                return response.json()

            logger.error(
                "Failed to create MPS credit purchase URL: "
                f"{response.status_code} - {response.text}"
            )
            raise httpx.HTTPStatusError(
                f"Failed to create MPS credit purchase URL: {response.text}",
                request=response.request,
                response=response,
            )

    async def list_payments(
        self, organization_id: int, created_by: Optional[str] = None
    ) -> dict:
        """List the org's paid credit top-ups, newest first, with invoices."""
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(
                f"{await self._billing_url(organization_id)}/payments",
                headers=await self._tenant_headers(
                    organization_id=organization_id,
                    created_by=created_by,
                ),
            )
            response.raise_for_status()
            return response.json()

    async def get_invoice_pdf(
        self,
        organization_id: int,
        payment_order_id: int,
        created_by: Optional[str] = None,
    ) -> httpx.Response:
        """Fetch a paid top-up's invoice PDF; raises httpx.HTTPStatusError."""
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(
                f"{await self._billing_url(organization_id)}"
                f"/invoices/{payment_order_id}/pdf",
                headers=await self._tenant_headers(
                    organization_id=organization_id,
                    created_by=created_by,
                ),
            )
            response.raise_for_status()
            return response

    async def get_credit_ledger(
        self,
        organization_id: int,
        page: int = 1,
        limit: int = 50,
        created_by: Optional[str] = None,
        entry_type: Optional[str] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> dict:
        """Get the MPS balance and ledger, optionally filtered before pagination."""
        params: dict[str, str | int] = {"page": page, "limit": limit}
        if entry_type is not None:
            params["entry_type"] = entry_type
        if start_date is not None:
            params["start_date"] = start_date.isoformat()
        if end_date is not None:
            params["end_date"] = end_date.isoformat()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(
                f"{await self._billing_url(organization_id)}/ledger",
                params=params,
                headers=await self._tenant_headers(
                    organization_id=organization_id,
                    created_by=created_by,
                ),
            )

            if response.status_code == 200:
                return response.json()

            logger.error(
                "Failed to get MPS credit ledger: "
                f"{response.status_code} - {response.text}"
            )
            raise httpx.HTTPStatusError(
                f"Failed to get MPS credit ledger: {response.text}",
                request=response.request,
                response=response,
            )

    async def get_billing_pricing(self, organization_id: int) -> dict:
        """Return MPS-owned effective platform and Dograh model prices for an org."""
        if DEPLOYMENT_MODE == "oss":
            raise ValueError("OSS deployments do not fetch hosted billing prices")

        operation = "get_billing_pricing"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(
                    f"{await self._billing_url(organization_id)}/pricing",
                    headers=await self._tenant_headers(organization_id=organization_id),
                )

                if response.status_code == 200:
                    return response.json()

                raise MPSUnavailableError(
                    operation,
                    status_code=response.status_code,
                )
        except MPSUnavailableError as exc:
            _log_mps_dependency_failure(
                exc,
                operation=operation,
                organization_id=organization_id,
            )
            raise
        except httpx.RequestError as exc:
            _log_mps_dependency_failure(
                exc,
                operation=operation,
                organization_id=organization_id,
            )
            raise MPSUnavailableError(operation) from exc

    async def get_service_key_pricing(
        self, service_key: str, *, organization_id: int | None = None
    ) -> dict | None:
        """MPS prices for the account behind a Dograh service key.

        For self-hosted installs, where the key is the only credential. None
        when MPS will not price the key: one with no account, or an MPS that
        predates the route.
        """
        operation = "get_service_key_pricing"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(
                    f"{self.base_url}/api/v1/billing/pricing/self",
                    headers={"Authorization": f"Bearer {service_key}"},
                )
            if response.status_code == 200:
                return response.json()
            if response.status_code in (401, 403, 404):
                logger.info(
                    "MPS did not price the connected service key for org "
                    f"{organization_id}: {response.status_code}"
                )
                return None
            raise MPSUnavailableError(operation, status_code=response.status_code)
        except MPSUnavailableError as exc:
            _log_mps_dependency_failure(
                exc, operation=operation, organization_id=organization_id
            )
            raise
        except httpx.RequestError as exc:
            _log_mps_dependency_failure(
                exc, operation=operation, organization_id=organization_id
            )
            raise MPSUnavailableError(operation) from exc

    async def ensure_billing_account_v2(
        self,
        organization_id: int,
        created_by: Optional[str] = None,
    ) -> dict:
        """Create or return the MPS v2 billing account for an organization."""
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(
                f"{await self._billing_url(organization_id)}/balance",
                headers=await self._tenant_headers(
                    organization_id=organization_id,
                    created_by=created_by,
                ),
            )

            if response.status_code == 200:
                return response.json()

            logger.error(
                "Failed to ensure MPS billing account v2: "
                f"{response.status_code} - {response.text}"
            )
            raise httpx.HTTPStatusError(
                f"Failed to ensure MPS billing account v2: {response.text}",
                request=response.request,
                response=response,
            )

    async def authorize_workflow_run_start(
        self,
        *,
        organization_id: int,
        workflow_run_id: int | None = None,
        service_key: Optional[str] = None,
        require_correlation_id: bool = False,
        minimum_credits: float | None = None,
        metadata: Optional[dict] = None,
        created_by: Optional[str] = None,
    ) -> dict:
        """Authorize a hosted workflow run and optionally mint its MPS correlation."""
        payload = {
            "workflow_run_id": workflow_run_id,
            "deployment_id": DOGRAH_DEPLOYMENT_ID,
            "service_key": service_key,
            "require_correlation_id": require_correlation_id,
            "metadata": metadata or {},
        }
        if minimum_credits is not None:
            payload["minimum_credits"] = minimum_credits

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{await self._billing_url(organization_id)}/run-authorization",
                json=payload,
                headers=await self._tenant_headers(
                    organization_id=organization_id,
                    created_by=created_by,
                ),
            )

            if response.status_code == 200:
                return response.json()

            logger.warning(
                "Failed to authorize MPS workflow run start: "
                f"{response.status_code} - {response.text}"
            )
            raise httpx.HTTPStatusError(
                f"Failed to authorize MPS workflow run start: {response.text}",
                request=response.request,
                response=response,
            )

    async def authorize_service_key_run_start(
        self,
        *,
        service_key: str,
        workflow_run_id: int | None = None,
        require_correlation_id: bool = False,
        minimum_credits: float | None = None,
        metadata: Optional[dict] = None,
    ) -> dict:
        """Authorize an OSS run using the configured service key as identity."""
        payload = {
            "workflow_run_id": workflow_run_id,
            "deployment_id": DOGRAH_DEPLOYMENT_ID,
            "require_correlation_id": require_correlation_id,
            "metadata": metadata or {},
        }
        if minimum_credits is not None:
            payload["minimum_credits"] = minimum_credits

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/service-keys/run-authorization/self",
                json=payload,
                headers={
                    "Authorization": f"Bearer {service_key}",
                    "Content-Type": "application/json",
                },
            )

            if response.status_code == 200:
                return response.json()

            logger.warning(
                "Failed to authorize MPS service-key workflow run start: "
                f"{response.status_code} - {response.text}"
            )
            raise httpx.HTTPStatusError(
                f"Failed to authorize MPS service-key workflow run start: {response.text}",
                request=response.request,
                response=response,
            )

    async def create_correlation_id(
        self,
        *,
        service_key: str,
        workflow_run_id: int | None = None,
    ) -> dict:
        """Mint a server-generated correlation ID for managed model services."""
        payload: dict[str, int | str] = {"deployment_id": DOGRAH_DEPLOYMENT_ID}
        if workflow_run_id is not None:
            payload["workflow_run_id"] = workflow_run_id

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/service-keys/correlation-id/self",
                json=payload,
                headers={
                    "Authorization": f"Bearer {service_key}",
                    "Content-Type": "application/json",
                },
            )

            if response.status_code == 200:
                return response.json()

            logger.error(
                "Failed to create correlation ID: "
                f"{response.status_code} - {response.text}"
            )
            raise httpx.HTTPStatusError(
                f"Failed to create correlation ID: {response.text}",
                request=response.request,
                response=response,
            )

    async def create_agent_builder_completion(
        self,
        *,
        service_key: str,
        messages: list[dict],
        max_tokens: int,
        metadata: dict | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
    ) -> dict:
        """Request one billed Agent Builder completion.

        Authenticate with the caller's configured Dograh Service Key. MPS owns
        model selection, request identity, price snapshot and credit settlement.
        Return the full response, preserving provider reasoning/tool metadata.

        Transport and HTTP failures propagate to the caller.
        """
        headers = {"Authorization": f"Bearer {service_key}"}
        metadata = {
            key: value
            for key, value in (metadata or {}).items()
            if key not in {"correlation_id", "mps_billing_version"}
        }
        # Only W3C trace context; never forward baggage or caller credentials to
        # another destination. MPS remains responsible for the generation span.
        TraceContextTextMapPropagator().inject(headers)
        # Builder-only call. The build stage can generate a full @dograh/sdk
        # workflow, which can run longer than a chat turn; keep this under the
        # 300s builder step deadline (service.py) so that stays the outer bound.
        async with httpx.AsyncClient(timeout=httpx.Timeout(290, connect=10)) as client:
            response = await client.post(
                f"{self.base_url.rstrip('/')}/api/v1/agent-builder/chat/completions",
                headers=headers,
                json={
                    "messages": messages,
                    "stream": False,
                    "max_tokens": max_tokens,
                    "tools": tools,
                    "tool_choice": tool_choice,
                    "metadata": metadata,
                },
            )
            response.raise_for_status()
            return response.json()

    async def report_platform_usage(
        self,
        *,
        organization_id: int,
        correlation_id: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        workflow_run_id: int | None = None,
        metadata: Optional[dict] = None,
    ) -> dict:
        """Report hosted Dograh platform usage for a completed workflow run."""
        if DEPLOYMENT_MODE == "oss":
            raise ValueError("OSS deployments must not report platform usage to MPS")
        if not correlation_id and duration_seconds is None:
            raise ValueError(
                "Platform usage reports require correlation_id or duration_seconds"
            )

        payload: dict = {
            "deployment_id": DOGRAH_DEPLOYMENT_ID,
            "metadata": metadata or {},
        }
        if correlation_id:
            payload["correlation_id"] = correlation_id
        if duration_seconds is not None:
            payload["duration_seconds"] = duration_seconds
        if workflow_run_id is not None:
            payload["workflow_run_id"] = workflow_run_id

        url = f"{await self._billing_url(organization_id)}/platform-usage"
        headers = await self._tenant_headers(organization_id=organization_id)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(url, json=payload, headers=headers)

        if response.status_code == 200:
            return response.json()

        logger.error(
            f"Failed to report platform usage: {response.status_code} - {response.text}"
        )
        raise httpx.HTTPStatusError(
            f"Failed to report platform usage: {response.text}",
            request=response.request,
            response=response,
        )

    async def transcribe_audio(
        self,
        audio_data: bytes,
        filename: str = "audio.wav",
        content_type: str = "audio/wav",
        language: str = "en",
        model: str = "default",
        correlation_id: Optional[str] = None,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> dict:
        """
        Transcribe an audio file via MPS STT API.

        Args:
            audio_data: Raw audio bytes
            filename: Name of the audio file
            content_type: MIME type of the audio (e.g., audio/wav, audio/mp3)
            language: Language code for transcription (default: "en")
            model: Model tier name (default: "default")
            correlation_id: Optional correlation ID for tracking
            organization_id: Organization ID (for authenticated mode)
            created_by: User provider ID (for OSS mode)

        Returns:
            Dictionary containing transcription result with keys like
            'transcript', 'duration_seconds', etc.

        Raises:
            httpx.HTTPStatusError: If the API call fails
        """
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
            files = {
                "file": (filename, audio_data, content_type),
            }
            data = {
                "language": language,
                "model": model,
            }
            if correlation_id:
                data["correlation_id"] = correlation_id

            service_key = await self._runtime_service_key(organization_id)
            if not correlation_id:
                correlation = await self.create_correlation_id(service_key=service_key)
                correlation_id = correlation["correlation_id"]
            data["correlation_id"] = correlation_id
            data["mps_billing_version"] = "2"
            headers = {"Authorization": f"Bearer {service_key}"}
            # Remove Content-Type so httpx sets the correct multipart boundary
            headers.pop("Content-Type", None)

            response = await client.post(
                f"{self.base_url}/api/v1/stt/transcribe",
                files=files,
                data=data,
                headers=headers,
            )

            if response.status_code == 200:
                return response.json()
            else:
                logger.error(
                    f"Failed to transcribe audio: {response.status_code} - {response.text}"
                )
                raise httpx.HTTPStatusError(
                    f"Failed to transcribe audio: {response.text}",
                    request=response.request,
                    response=response,
                )

    def validate_service_key(
        self,
        service_key: str,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> bool:
        """
        Synchronously validate a Dograh service key by checking usage via MPS.

        Returns True if the key is valid and False only when MPS authoritatively
        rejects the credential. Dependency failures raise ``MPSUnavailableError``
        so callers never misreport a Dograh outage as a customer configuration error.
        """
        operation = "validate_service_key"
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(
                    f"{self.base_url}/api/v1/service-keys/usage/self",
                    headers={
                        "Authorization": f"Bearer {service_key}",
                        "Content-Type": "application/json",
                    },
                )
                if response.status_code == 200:
                    return True
                if response.status_code in _INVALID_SERVICE_KEY_STATUSES:
                    return False
                raise MPSUnavailableError(
                    operation,
                    status_code=response.status_code,
                )
        except MPSUnavailableError as exc:
            _log_mps_dependency_failure(
                exc,
                operation=operation,
                organization_id=organization_id,
            )
            raise
        except httpx.RequestError as exc:
            _log_mps_dependency_failure(
                exc,
                operation=operation,
                organization_id=organization_id,
            )
            raise MPSUnavailableError(operation) from exc

    async def get_voices(
        self,
        provider: str,
        model: Optional[str] = None,
        language: Optional[str] = None,
        q: Optional[str] = None,
        gender: Optional[str] = None,
        accent: Optional[str] = None,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> dict:
        """
        Get available voices for a TTS provider from MPS.

        Args:
            provider: TTS provider name (elevenlabs, deepgram, sarvam, cartesia, rime)
            model: Optional model ID to filter voices (e.g., "arcana", "mistv2")
            language: Optional language code to filter voices (e.g., "eng", "en")
            organization_id: Organization ID (for authenticated mode)
            created_by: User provider ID (for OSS mode)

        Returns:
            Dictionary containing provider name and list of voices

        Raises:
            MPSUnavailableError: If MPS cannot return the voice catalog
        """
        operation = "get_voices"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                params = {}
                if model:
                    params["model"] = model
                if language:
                    params["language"] = language
                if q:
                    params["q"] = q
                if gender:
                    params["gender"] = gender
                if accent:
                    params["accent"] = accent
                response = await client.get(
                    f"{self.base_url}/api/v1/voice-proxy/{provider}/voices",
                    headers=await self._tenant_headers(organization_id, created_by),
                    params=params,
                )

                if response.status_code == 200:
                    return response.json()

                raise MPSUnavailableError(
                    operation,
                    status_code=response.status_code,
                )
        except MPSUnavailableError as exc:
            _log_mps_dependency_failure(
                exc,
                operation=operation,
                organization_id=organization_id,
                requested_provider=provider,
            )
            raise
        except httpx.RequestError as exc:
            _log_mps_dependency_failure(
                exc,
                operation=operation,
                organization_id=organization_id,
                requested_provider=provider,
            )
            raise MPSUnavailableError(operation) from exc

    async def process_document(
        self,
        file_path: str,
        filename: str,
        content_type: str,
        retrieval_mode: str = "chunked",
        max_tokens: int = 128,
        chunk_overlap_tokens: int = 0,
        merge_peers: bool = True,
        tokenizer_model: Optional[str] = None,
        correlation_id: Optional[str] = None,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> dict:
        """Convert + chunk a document via MPS /document/process.

        Returns a dict matching DocumentProcessResponse in MPS:
            {
              "mode": "chunked" | "full_document",
              "docling_metadata": {...},
              "full_text": str | None,   # populated only in full_document mode
              "chunks": [...],           # populated only in chunked mode
            }

        Timeout is 300s to match the ALB idle_timeout configured in
        infrastructure/mps/main.tf. Raises on non-2xx responses.
        """
        data = {
            "retrieval_mode": retrieval_mode,
            "max_tokens": str(max_tokens),
            "chunk_overlap_tokens": str(chunk_overlap_tokens),
            "merge_peers": str(merge_peers).lower(),
        }
        if tokenizer_model is not None:
            data["tokenizer_model"] = tokenizer_model
        if correlation_id:
            data["correlation_id"] = correlation_id

        service_key = await self._runtime_service_key(organization_id)
        headers = {"Authorization": f"Bearer {service_key}"}
        # Remove JSON content-type so httpx sets the correct multipart boundary.
        headers.pop("Content-Type", None)

        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            with open(file_path, "rb") as fh:
                files = {"file": (filename, fh.read(), content_type)}

            response = await client.post(
                f"{self.base_url}/api/v1/document/process",
                files=files,
                data=data,
                headers=headers,
            )

            if response.status_code == 200:
                return response.json()

            logger.error(
                f"Failed to process document: {response.status_code} - {response.text}"
            )
            raise httpx.HTTPStatusError(
                f"Failed to process document: {response.text}",
                request=response.request,
                response=response,
            )

    async def call_workflow_api(
        self,
        call_type: str,
        use_case: str,
        activity_description: str,
        organization_id: Optional[int] = None,
        created_by: Optional[str] = None,
    ) -> dict:
        """
        Call the MPS workflow creation API using the configured service key.

        Uses the selected Dograh provider or an active saved Dograh connection.
        OSS users without an organization retain legacy owner-based access.

        Args:
            call_type: INBOUND or OUTBOUND
            use_case: Description of the use case
            activity_description: Description of what the agent should do
            organization_id: Organization ID (for authenticated mode)
            created_by: User provider ID (for OSS mode)

        Returns:
            Workflow data from MPS API

        Raises:
            HTTPException: If the API call fails
        """
        if DEPLOYMENT_MODE == "oss" and organization_id is None and created_by:
            headers = self._get_headers(created_by=created_by)
        else:
            service_key = await self._runtime_service_key(organization_id)
            headers = {"Authorization": f"Bearer {service_key}"}
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            response = await client.post(
                f"{self.base_url}/api/v1/workflow/create-workflow",
                json={
                    "call_type": call_type,
                    "use_case": use_case,
                    "activity_description": activity_description,
                },
                headers=headers,
            )

            if response.status_code == 200:
                return response.json()
            else:
                logger.error(
                    f"Failed to create workflow: {response.status_code} - {response.text}"
                )
                raise httpx.HTTPStatusError(
                    f"Failed to create workflow: {response.text}",
                    request=response.request,
                    response=response,
                )

    # Connect Dograh account: a self-hosted install starts a request and polls
    # for its key; the hosted app looks the request up and approves it for the
    # signed-in person's team.

    _CONNECT_PATH = "/api/v1/service-keys/connect"
    # MPS writes these details for people (expired code, already approved,
    # too many requests), so they pass through to the UI unchanged.
    _CONNECT_PASSTHROUGH_STATUSES = frozenset({400, 403, 404, 409, 410, 429})

    async def _connect_call(
        self,
        operation: str,
        method: str,
        path: str,
        *,
        headers: dict,
        json: dict | None = None,
        organization_id: int | None = None,
    ) -> dict:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.request(
                    method,
                    f"{self.base_url}{self._CONNECT_PATH}{path}",
                    headers=headers,
                    json=json,
                )
        except httpx.RequestError as exc:
            _log_mps_dependency_failure(
                exc, operation=operation, organization_id=organization_id
            )
            raise MPSUnavailableError(operation) from exc
        if response.status_code == 200:
            return response.json()
        if response.status_code in self._CONNECT_PASSTHROUGH_STATUSES:
            try:
                body = response.json()
            except ValueError:
                body = None
            detail = body.get("detail") if isinstance(body, dict) else None
            raise HTTPException(
                status_code=response.status_code,
                detail=detail if isinstance(detail, str) else "Request failed",
            )
        error = MPSUnavailableError(operation, status_code=response.status_code)
        _log_mps_dependency_failure(
            error, operation=operation, organization_id=organization_id
        )
        raise error

    async def start_account_connect(
        self, *, install_name: str, created_by: str
    ) -> dict:
        """Start connecting this self-hosted install to a Dograh account."""
        return await self._connect_call(
            "start_account_connect",
            "POST",
            "/start",
            headers={"Content-Type": "application/json"},
            json={
                "install_name": install_name,
                "created_by": created_by,
            },
        )

    async def poll_account_connect(self, device_code: str) -> dict:
        """Collect the approved key; delivery is retryable until acknowledged."""
        return await self._connect_call(
            "poll_account_connect",
            "POST",
            "/poll",
            headers={"Content-Type": "application/json"},
            json={"device_code": device_code},
        )

    async def email_account_connect(self, step: str, payload: dict) -> dict:
        if step not in {"start", "verify", "confirm"}:
            raise ValueError("Unknown email connection step")
        return await self._connect_call(
            f"email_connect_{step}",
            "POST",
            f"/email/{step}",
            headers={"Content-Type": "application/json"},
            json=payload,
        )

    async def acknowledge_account_connect(self, device_code: str) -> dict:
        """Confirm durable local storage so MPS can forget the delivery copy."""
        return await self._connect_call(
            "acknowledge_account_connect",
            "POST",
            "/acknowledge",
            headers={"Content-Type": "application/json"},
            json={"device_code": device_code},
        )

    async def get_account_connect_request(
        self, user_code: str, *, organization_id: int, created_by: str
    ) -> dict:
        """Describe a pending request so the person can recognise the install."""
        return await self._connect_call(
            "get_account_connect_request",
            "GET",
            f"/requests/{quote(user_code, safe='')}",
            headers=await self._tenant_headers(organization_id, created_by),
            organization_id=organization_id,
        )

    async def decide_account_connect_request(
        self,
        user_code: str,
        *,
        approve: bool,
        organization_id: int,
        created_by: str,
        team_name: str | None = None,
    ) -> dict:
        """Approve the request for the organization's team, or deny it."""
        decision = "approve" if approve else "deny"
        return await self._connect_call(
            f"{decision}_account_connect_request",
            "POST",
            f"/requests/{quote(user_code, safe='')}/{decision}",
            headers=await self._tenant_headers(organization_id, created_by),
            json=({"team_name": team_name} if approve else None),
            organization_id=organization_id,
        )


# Create a singleton instance
mps_service_key_client = MPSServiceKeyClient()
