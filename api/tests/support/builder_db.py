"""Organisations, users, agents and checkpoints on the test database for builder tests.

Rows written through the database client live in the test's transaction and
are rolled back. Checkpoints are read and written on their own connection, as
in production, so the ones a test writes are deleted when it ends.
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.base import empty_checkpoint
from sqlalchemy import delete, func, select, text

from api.db.models import (
    CheckpointBlobModel,
    CheckpointModel,
    CheckpointWriteModel,
    OrganizationModel,
    UserModel,
)
from api.services.workflow.builder_runtime.service import thread_id

CHECKPOINT_TABLES = (CheckpointWriteModel, CheckpointBlobModel, CheckpointModel)
DEFINITION = {"nodes": [], "edges": []}


@pytest.fixture(name="builder_db")
async def builder_db(db_session, async_session, test_engine, monkeypatch):
    monkeypatch.setattr(db_session, "engine", test_engine)
    threads: list[str] = []

    async def organization() -> OrganizationModel:
        row = OrganizationModel(provider_id=f"builder-org-{uuid4()}")
        async_session.add(row)
        await async_session.flush()
        return row

    async def user(organization_id: int | None = None) -> UserModel:
        """A user with an organisation selected; a new organisation unless given."""
        if organization_id is None:
            organization_id = (await organization()).id
        row = UserModel(
            provider_id=f"builder-user-{uuid4()}",
            selected_organization_id=organization_id,
        )
        async_session.add(row)
        await async_session.flush()
        return row

    async def agent(owner, definition: dict | None = None, name: str = "Agent"):
        """A saved agent with its first version published, as the builder creates one."""
        return await db_session.create_builder_workflow(
            workflow_uuid=str(uuid4()),
            name=name,
            workflow_definition=definition or DEFINITION,
            user_id=owner.id,
            organization_id=owner.selected_organization_id,
        )

    def thread(owner, conversation_id) -> str:
        name = thread_id(owner.selected_organization_id, owner.id, conversation_id)
        if name not in threads:
            threads.append(name)
        return name

    async def checkpoint(owner, conversation_id, values: dict) -> str:
        """Store a checkpoint for a conversation through the real saver."""
        name = thread(owner, conversation_id)
        state = empty_checkpoint()
        state["channel_values"] = values
        state["channel_versions"] = dict.fromkeys(values, "00000001.1")
        async with db_session.builder_checkpointer(name) as saver:
            await saver.aput(
                {"configurable": {"thread_id": name, "checkpoint_ns": ""}},
                state,
                {},
                state["channel_versions"],
            )
        return name

    async def uncommitted_checkpoint(owner, conversation_id) -> str:
        """Checkpoint rows inside the test's transaction, for deletion tests."""
        name = thread_id(owner.selected_organization_id, owner.id, conversation_id)
        async_session.add_all(
            [
                CheckpointModel(thread_id=name, checkpoint_id="one", checkpoint={}),
                CheckpointBlobModel(
                    thread_id=name, channel="messages", version="1", type="empty"
                ),
                CheckpointWriteModel(
                    thread_id=name,
                    checkpoint_id="one",
                    task_id="task",
                    idx=0,
                    channel="messages",
                    type="msgpack",
                    blob=b"",
                ),
            ]
        )
        await async_session.flush()
        return name

    async def checkpoint_rows(name: str) -> int:
        return sum(
            [
                await async_session.scalar(
                    select(func.count())
                    .select_from(table)
                    .where(table.thread_id == name)
                )
                for table in CHECKPOINT_TABLES
            ]
        )

    @asynccontextmanager
    async def browser(actor):
        """The builder routes as ``actor`` would call them."""
        from api.routes.workflow_builder import router
        from api.services.auth.depends import get_user

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_user] = lambda: actor
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client

    yield SimpleNamespace(
        client=db_session,
        session=async_session,
        organization=organization,
        user=user,
        agent=agent,
        thread=thread,
        checkpoint=checkpoint,
        uncommitted_checkpoint=uncommitted_checkpoint,
        checkpoint_rows=checkpoint_rows,
        browser=browser,
    )
    for name in threads:
        async with test_engine.begin() as connection:
            # Fail instead of waiting if the test's transaction still holds a row.
            await connection.execute(text("SET LOCAL lock_timeout = '3s'"))
            for table in CHECKPOINT_TABLES:
                await connection.execute(delete(table).where(table.thread_id == name))
