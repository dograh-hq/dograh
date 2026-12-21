"""Audit successful content authorization using identifiers only."""

from contextvars import ContextVar

from loguru import logger
from starlette.requests import HTTPConnection

from api.services import account_policy

_audit_context: ContextVar[dict] = ContextVar("content_audit", default={})


async def audit_context(connection: HTTPConnection):
    # Never retain a request, raw path, query string, headers or URL tokens.
    token = _audit_context.set(
        {
            "route": getattr(connection.scope.get("route"), "path", None),
            "peer_address": connection.client.host if connection.client else None,
        }
    )
    try:
        yield
    finally:
        _audit_context.reset(token)


def audit_fields():
    return _audit_context.get()


async def record_access(user, resource: str, ids, *, action: str = "content"):
    object_ids = [str(value) for value in ids]
    if not object_ids:
        return
    organization_id = user.selected_organization_id
    await account_policy.consume(
        action, organization_id, user=user, units=len(object_ids)
    )
    logger.bind(
        **audit_fields(),
        security_event="content_access",
        actor_user_id=user.id,
        api_key_id=getattr(user, "api_key_id", None),
        organization_id=organization_id,
        resource=resource,
        object_ids=object_ids,
        action=action,
    ).info("Content access authorized")


async def record_runs(user, context, runs):
    if context.can_read_call_content:
        await record_access(
            user,
            "workflow_run",
            (run["id"] if isinstance(run, dict) else run.id for run in runs),
        )
