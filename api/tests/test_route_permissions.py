"""Every route must say who may call it.

A route is acceptable when it does one of these:

* declares ``require(...)`` (or ``require_ws``), so a workspace permission is
  checked;
* is listed in ``SELF_ROUTES``: it needs a signed-in user but acts on the
  user themselves, so it must work even for someone with no workspace;
* is listed in ``PUBLIC_ROUTES`` / ``PUBLIC_PREFIXES``: it is reachable
  without signing in and protects itself some other way (a webhook
  signature, an embed token, an invitation token).

A new route that does none of these fails here. That is the point: nobody
should be able to add an endpoint that silently skips access control.
"""

from fastapi.routing import APIRoute, APIWebSocketRoute

from api.app import app
from api.services.auth import depends as auth
from api.services.auth.management import get_management_user, get_session_user
from api.services.authz.context import REQUIRED_PERMISSIONS_ATTR
from api.services.enterprise import enterprise, hosted_routers

API = "/api/v1"

AUTH_DEPENDENCIES = {
    auth.get_user,
    auth.get_local_session_user,
    auth.get_workspace_user,
    auth.get_user_with_selected_organization,
    auth.get_user_ws,
    get_management_user,
    get_session_user,
    auth.get_service_key_user,
    auth.get_verified_stack_user,
    auth.get_verified_stack_identity,
}

# Signed-in, but about the user rather than a workspace.
SELF_ROUTES = {
    # Deployment-wide news and personal visit state, independent of workspace.
    ("GET", f"{API}/updates"),
    ("GET", f"{API}/updates/status"),
    ("POST", f"{API}/updates/acknowledge"),
    ("GET", f"{API}/auth/me"),
    ("POST", f"{API}/auth/change-password"),
    ("GET", f"{API}/user/auth/user"),
    ("GET", f"{API}/user/access"),
    ("GET", f"{API}/user/onboarding-state"),
    ("PUT", f"{API}/user/onboarding-state"),
    ("GET", f"{API}/organizations/context"),
    # Moving between, creating and joining workspaces cannot depend on a
    # permission inside the workspace the user happens to have selected.
    ("POST", f"{API}/organizations/switch"),
}

PUBLIC_ROUTES = {
    ("GET", f"{API}/health"),
    ("GET", f"{API}/health/active-calls"),
    ("GET", f"{API}/health/autoscale-metric"),
    ("GET", f"{API}/metrics"),
    ("POST", f"{API}/auth/login"),
    ("POST", f"{API}/auth/signup"),
    ("GET", f"{API}/user/configurations/defaults"),
    ("GET", f"{API}/workflow/templates"),
}


if enterprise().installed:
    SELF_ROUTES.update(
        {
            ("POST", f"{API}/organizations/workspaces"),
            ("POST", f"{API}/organizations/invitations/accept"),
        }
    )
    PUBLIC_ROUTES.update(
        {
            # Guarded by the invitation token.
            ("GET", f"{API}/organizations/invitations/lookup"),
            ("POST", f"{API}/organizations/invitations/signup"),
        }
    )

if enterprise().license_provider is not None:
    # The installation administrator manages self-hosted licences.
    SELF_ROUTES.update(
        {
            ("GET", f"{API}/license"),
            ("PUT", f"{API}/license"),
            ("DELETE", f"{API}/license"),
        }
    )

PUBLIC_PREFIXES = (
    # Telephony provider webhooks and media sockets; all but initiate-call,
    # which is checked separately below.
    f"{API}/telephony/",
    # Embeds, public agent triggers and tokenised artifact downloads.
    f"{API}/public/",
    f"{API}/ws/public/",
    f"{API}/agent-stream/",
)


def _dependency_calls(dependant) -> set:
    calls = {dependant.call}
    for sub in dependant.dependencies:
        calls |= _dependency_calls(sub)
    return calls


def _routes():
    # The hosted package has its own exact route and guard inventory. Only
    # exclude endpoints actually registered by that package, never a URL prefix.
    hosted = {r.endpoint for router in hosted_routers() for r in router.routes}
    for route in app.routes:
        if getattr(route, "endpoint", None) in hosted:
            continue
        if isinstance(route, APIRoute):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                yield method, route.path, route
        elif isinstance(route, APIWebSocketRoute):
            yield "WS", route.path, route


def _classify(method: str, path: str, route) -> str:
    calls = _dependency_calls(route.dependant)
    if (method, path) in SELF_ROUTES and path == f"{API}/license":
        required = get_session_user if method == "GET" else get_management_user
        return "self" if required in calls else "missing-license-session"
    if any(hasattr(call, REQUIRED_PERMISSIONS_ATTR) for call in calls):
        return "permission"
    authenticated = bool(calls & AUTH_DEPENDENCIES)
    if (method, path) in SELF_ROUTES:
        return "self" if authenticated else "self-but-unauthenticated"
    if authenticated:
        return "authenticated-without-permission"
    if (method, path) in PUBLIC_ROUTES or path.startswith(PUBLIC_PREFIXES):
        return "public"
    return "undeclared"


def test_every_route_declares_its_access():
    problems = [
        f"{method} {path}: {kind}"
        for method, path, route in _routes()
        if (kind := _classify(method, path, route))
        not in {"permission", "self", "public"}
    ]
    assert not problems, (
        "Routes without declared access control. Add Depends(require(Perm.X)), "
        "or list the route in SELF_ROUTES / PUBLIC_ROUTES with a reason:\n"
        + "\n".join(problems)
    )


def test_allow_lists_have_no_stale_entries():
    """An allow-list entry for a route that no longer exists is a trap: a new
    route could later reuse the path and inherit the exemption."""
    existing = {(method, path) for method, path, _ in _routes()}
    stale = sorted((SELF_ROUTES | PUBLIC_ROUTES) - existing)
    assert not stale, f"Allow-listed routes that do not exist: {stale}"


def test_initiate_call_is_not_public():
    """It sits under the public telephony prefix but places real calls."""
    route = next(
        route
        for method, path, route in _routes()
        if (method, path) == ("POST", f"{API}/telephony/initiate-call")
    )
    assert _classify("POST", route.path, route) == "permission"
