import os
from typing import Any
from urllib.parse import quote

import aiohttp
from fastapi import HTTPException


def _stack_setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise HTTPException(
            status_code=502, detail="Stack is not configured on this deployment."
        )
    return value


class StackAuthUserSearchError(Exception):
    """Raised when Stack Auth user search fails unexpectedly."""


class StackAuthSessionError(Exception):
    """Raised when Stack Auth cannot create an impersonation session."""


class StackAuth:
    def __init__(self):
        self.project_id = os.environ.get("STACK_AUTH_PROJECT_ID")
        self.secret_server_key = os.environ.get("STACK_SECRET_SERVER_KEY")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _strip_bearer(self, access_token: str | None) -> str | None:
        """Remove the leading "Bearer " prefix from the token if present."""
        if not access_token:
            return None
        if access_token.startswith("Bearer "):
            return access_token.split(" ", 1)[1]
        return access_token

    async def get_user(self, access_token: str):
        if not access_token:
            return None

        access_token = self._strip_bearer(access_token)

        url = os.environ.get("STACK_AUTH_API_URL") + "/api/v1/users/me"
        headers = {
            "x-stack-access-type": "server",
            "x-stack-project-id": self.project_id,
            "x-stack-secret-server-key": self.secret_server_key,
            "x-stack-access-token": access_token,
        }

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as response:
                response = await response.json()
                if response.get("is_restricted") or response.get("restricted_by_admin"):
                    return None
                if "id" in response:
                    return response
                else:
                    return None

    async def get_user_by_id(self, stack_user_id: str) -> dict[str, Any]:
        """Read a user as Stack holds them now, without their session."""
        url = (
            os.environ.get("STACK_AUTH_API_URL")
            + f"/api/v1/users/{quote(stack_user_id, safe='')}"
        )
        headers = {
            "x-stack-access-type": "server",
            "x-stack-project-id": self.project_id,
            "x-stack-secret-server-key": self.secret_server_key,
        }
        timeout = aiohttp.ClientTimeout(total=3)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as response:
                response.raise_for_status()
                return await response.json()

    async def impersonate(self, stack_user_id: str):
        url = os.environ.get("STACK_AUTH_API_URL") + "/api/v1/auth/sessions"
        headers = {
            "x-stack-access-type": "server",
            "x-stack-project-id": self.project_id,
            "x-stack-secret-server-key": self.secret_server_key,
        }

        data = {
            "user_id": stack_user_id,
            "expires_in_millis": 3600000,
            "is_impersonation": True,
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, json=data) as response:
                    if response.status >= 400:
                        raise StackAuthSessionError(
                            "Stack Auth session creation failed"
                        )

                    return await response.json()
        except (aiohttp.ClientError, ValueError) as exc:
            raise StackAuthSessionError("Stack Auth session creation failed") from exc

    async def find_users_by_email(self, email: str) -> list[dict[str, Any]]:
        """Return Stack Auth users whose primary email exactly matches."""
        normalized_email = email.strip().lower()
        url = os.environ.get("STACK_AUTH_API_URL") + "/api/v1/users"
        headers = {
            "x-stack-access-type": "server",
            "x-stack-project-id": self.project_id,
            "x-stack-secret-server-key": self.secret_server_key,
        }
        params = {
            "query": normalized_email,
            "limit": "10",
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, params=params) as response:
                    if response.status >= 400:
                        raise StackAuthUserSearchError("Stack Auth user search failed")

                    payload = await response.json()
        except (aiohttp.ClientError, ValueError) as exc:
            raise StackAuthUserSearchError("Stack Auth user search failed") from exc

        users = payload.get("items", []) if isinstance(payload, dict) else []
        if not isinstance(users, list):
            return []

        return [
            user
            for user in users
            if isinstance(user, dict)
            and self._stack_user_has_email(user, normalized_email)
        ]

    def _stack_user_has_email(self, user: dict[str, Any], email: str) -> bool:
        primary_email = user.get("primary_email")
        return isinstance(primary_email, str) and primary_email.lower() == email

    # ------------------------------------------------------------------
    # Team & user management helpers
    # ------------------------------------------------------------------

    async def workspace_request(
        self,
        method: str,
        path: str,
        body: dict | None,
        *,
        token: str | None,
        already_done: str | None = None,
    ) -> dict:
        """Use the caller's Stack permissions when a client access token is supplied."""
        headers = {"x-stack-project-id": self.project_id}
        if token:
            headers.update(
                {
                    "x-stack-access-type": "client",
                    "x-stack-publishable-client-key": _stack_setting(
                        "STACK_PUBLISHABLE_CLIENT_KEY"
                    ),
                    "x-stack-access-token": self._strip_bearer(token),
                }
            )
        else:
            headers.update(
                {
                    "x-stack-access-type": "server",
                    "x-stack-secret-server-key": self.secret_server_key,
                }
            )
        url = _stack_setting("STACK_AUTH_API_URL") + "/api/v1" + path
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10)
            ) as session:
                async with session.request(
                    method, url, headers=headers, json=body, allow_redirects=False
                ) as response:
                    if 200 <= response.status < 300 and (
                        method == "DELETE" or response.status == 204
                    ):
                        return {}
                    try:
                        data = await response.json(content_type=None)
                    except ValueError:
                        data = None
                    if not isinstance(data, dict):
                        data = {}
                    if not 200 <= response.status < 300:
                        if already_done and data.get("code") == already_done:
                            return {}
                        raise HTTPException(
                            status_code=response.status
                            if response.status in (400, 401, 403, 404, 409, 429)
                            else 502,
                            detail=data.get("message")
                            or "Stack could not update the workspace.",
                        )
                    return data
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="Could not reach Stack to update the workspace."
            ) from exc


stackauth = StackAuth()
