"""Name the signed-in caller of every refused request, so probing can be tied to an account.

The access log only has the address, and scanners change it on every request.
"""

from loguru import logger
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.utils.request_actor import actor_fields, clear_actor

REFUSED = frozenset({403, 404, 405, 422})


class RefusedRequestLogMiddleware:
    """Plain ASGI: BaseHTTPMiddleware runs the route in another task, where the caller set by authentication is lost."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        clear_actor()

        async def send_and_log(message: Message) -> None:
            if (
                message["type"] == "http.response.start"
                and message["status"] in REFUSED
            ):
                actor = actor_fields()
                # The route template, never the path: a path can carry a token.
                route = getattr(scope.get("route"), "path", None)
                if actor.get("account_id") and route:
                    logger.bind(
                        security_event="request_refused",
                        refused_route=f"{scope['method']} {route}",
                        refused_status=message["status"],
                        **actor,
                    ).info("Refused a request from a signed-in caller")
            await send(message)

        await self.app(scope, receive, send_and_log)
