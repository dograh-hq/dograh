from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from zoneinfo import ZoneInfo

_TEMPLATE_TIME: ContextVar[datetime | None] = ContextVar("template_time", default=None)


@contextmanager
def template_clock(now: datetime | None):
    """Freeze built-ins for an offline replay without changing other requests."""
    if now is not None and now.tzinfo is None:
        raise ValueError("Template clock requires a timezone-aware timestamp")
    token = _TEMPLATE_TIME.set(now)
    try:
        yield
    finally:
        _TEMPLATE_TIME.reset(token)


def template_now(tz: ZoneInfo) -> datetime:
    frozen = _TEMPLATE_TIME.get()
    return frozen.astimezone(tz) if frozen else datetime.now(tz)


def frozen_template_time() -> datetime | None:
    return _TEMPLATE_TIME.get()
