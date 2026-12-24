from contextvars import ContextVar

from fastapi import HTTPException
from fastmcp.server.dependencies import get_http_headers
from opentelemetry import trace

from api.db.models import UserModel
from api.services.auth.depends import _handle_api_key_auth
from api.services.authz.context import ensure_permission, resolve_auth_context
from api.services.authz.permissions import Perm
from api.utils.request_actor import clear_actor, set_actor

# Set only by the authenticated, in-process builder relay. Never populated from
# request headers or model arguments; ContextVar keeps concurrent users isolated.
builder_mcp_user: ContextVar[UserModel | None] = ContextVar(
    "builder_mcp_user", default=None
)
builder_mcp_operation: ContextVar[str | None] = ContextVar(
    "builder_mcp_operation", default=None
)


async def authenticate_mcp_request(*permissions: Perm) -> UserModel:
    """Resolve the authenticated Dograh user for an MCP tool invocation.

    ``permissions`` are what the tool needs; the caller must hold all of them
    in the API key's organization. MCP tools do not go through the HTTP
    routes, so this is where their access is enforced.

    Accepts either `X-API-Key: <key>` or `Authorization: Bearer <key>`,
    reusing the API-key flow from `api.services.auth.depends`.

    Tags the active span with the authenticated identity. MCP authoring spans
    use the default project for external clients. Builder calls join the
    organization-scoped builder trace.
    """
    clear_actor()
    if (user := builder_mcp_user.get()) is not None:
        set_actor(user)
        await _authorize(user, permissions)
        _stamp_identity(user)
        return user
    # FastMCP strips Authorization by default unless explicitly included.
    # Preserve it here so Bearer API keys work for MCP tool invocations.
    headers = get_http_headers(include={"authorization"})
    api_key = headers.get("x-api-key")
    if not api_key:
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            api_key = auth.split(" ", 1)[1].strip()
    if not api_key:
        raise HTTPException(
            status_code=401,
            detail="Missing API key — send X-API-Key or Authorization: Bearer <key>",
        )
    user = await _handle_api_key_auth(api_key)
    set_actor(user)
    await _authorize(user, permissions)

    _stamp_identity(user)
    return user


async def _authorize(user: UserModel, permissions: tuple[Perm, ...]) -> None:
    context = await resolve_auth_context(user)
    for permission in permissions:
        ensure_permission(context, permission)


def _stamp_identity(user: UserModel) -> None:
    span = trace.get_current_span()
    if span.is_recording():
        org_id = user.selected_organization_id
        # Intentionally NOT `dograh.org_id` — that attribute triggers the
        # per-org Langfuse routing for pipeline spans, and MCP traffic
        # from external clients should land in the default project. In-app
        # builder spans inherit their org routing from the builder context.
        # Exposed under `mcp.org_id` for Langfuse UI filtering without
        # affecting the router.
        span.set_attribute("mcp.org_id", str(org_id))
        span.set_attribute("mcp.user_id", str(user.id))
        span.set_attribute("user.id", str(user.id))
