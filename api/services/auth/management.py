"""Authentication for management scopes independent of workspace membership."""

from typing import Annotated

from fastapi import Depends, Header, HTTPException

from api.constants import AUTH_PROVIDER
from api.db.models import UserModel
from api.services.auth import depends
from api.services.auth.stack_auth import stackauth


async def get_session_user(
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> UserModel:
    """A workspace key must never borrow its creator's wider authority."""
    if x_api_key is not None:
        raise HTTPException(403, "A user session is required.")
    if not authorization:
        raise HTTPException(401, "A user session is required.")
    return await depends.get_workspace_user(authorization)


async def get_management_user(user: UserModel = Depends(get_session_user)) -> UserModel:
    """Require positive confirmation of the user's own interactive session.

    Stack hides delegated sessions from the client's list. A missing current
    session is therefore a denial too. Never take this claim from the browser.
    This establishes identity only. Each management scope checks its own grants.
    """
    if AUTH_PROVIDER == "local":
        return user
    session = depends.workspace_session.get()
    if AUTH_PROVIDER == "stack" and session and session.provider_id == user.provider_id:
        try:
            response = await stackauth.workspace_request(
                "GET", "/auth/sessions?user_id=me", None, token=session.access_token
            )
        except HTTPException:
            raise HTTPException(503, "Session verification unavailable.") from None
        items = response.get("items")
        if isinstance(items, list):
            current = [
                s
                for s in items
                if isinstance(s, dict) and s.get("is_current_session") is True
            ]
            if (
                len(current) == 1
                and current[0].get("user_id") == user.provider_id
                and current[0].get("is_impersonation") is False
            ):
                return user
    raise HTTPException(403, "Sign in directly to administer this resource.")
