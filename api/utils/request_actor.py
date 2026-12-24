"""The authenticated caller, for security log lines written far from the route."""

from contextvars import ContextVar

_actor: ContextVar[dict | None] = ContextVar("request_actor", default=None)


def set_actor(user) -> None:
    """``account_id`` is the identity provider's id, the same in every region.

    Only logs use this, so an incomplete user must not fail the request.
    """
    _actor.set(
        {
            "account_id": getattr(user, "provider_id", None),
            "organization_id": getattr(user, "selected_organization_id", None),
        }
    )


def clear_actor() -> None:
    _actor.set(None)


def actor_fields() -> dict:
    return dict(_actor.get() or {})
