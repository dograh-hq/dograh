"""Log out-of-scope ORM loads on explicitly tenant-bound read paths."""

from contextlib import asynccontextmanager

from loguru import logger
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession


@asynccontextmanager
async def tenant_read(session_factory, organization_id):
    """Observe ORM loads. Each query still filters by organization."""
    async with session_factory() as session:

        def observe(_session, row):
            # Avoid implicit lazy loads or logging customer data.
            values = vars(row)
            actual = values.get("organization_id")
            if actual is not None and actual != organization_id:
                logger.bind(
                    security_event="tenant_scope_mismatch",
                    organization_id=organization_id,
                    object_organization_id=actual,
                    resource=type(row).__name__,
                    object_id=values.get("id"),
                ).error("Loaded an object outside the requested organization")

        if organization_id and isinstance(session, AsyncSession):
            event.listen(session.sync_session, "loaded_as_persistent", observe)
            try:
                yield session
            finally:
                event.remove(session.sync_session, "loaded_as_persistent", observe)
        else:
            yield session
