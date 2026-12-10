"""Durable worker orchestration with an in-memory repository for HTTP tests.

Database locking, admission, receipts and conversation storage are covered
separately against PostgreSQL.
"""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.db.builder_conversation_client import (
    _EDITABLE,
    _merged_checklist,
    _merged_notes,
)
from api.db.workflow_builder import BuilderBusy
from api.services.workflow.builder_runtime import execution
from api.services.workflow.builder_runtime.registry import HARNESS_VERSION


def _conversation_store(monkeypatch):
    """Conversation rows and agent memory, private to their owner like the real client."""
    rows, memory = {}, {}

    def owned(row, organization_id, user_id):
        return row["organization_id"] == organization_id and row["user_id"] == user_id

    async def create(
        *,
        conversation_id,
        organization_id,
        user_id,
        harness_version,
        workflow_id=None,
        continued_from=None,
        title="",
    ):
        row = rows.get(str(conversation_id))
        if row is None:
            now = datetime.now(UTC)
            row = rows[str(conversation_id)] = dict(
                id=str(conversation_id),
                organization_id=organization_id,
                user_id=user_id,
                workflow_id=workflow_id,
                title=title,
                summary=None,
                harness_version=harness_version,
                status="open",
                continued_from=continued_from,
                turn_trace=None,
                start_revision=None,
                start_definition=None,
                end_revision=None,
                undo_definition=None,
                changes={},
                transcript=None,
                created_at=now,
                last_activity_at=now,
                closed_at=None,
                checkpoints_deleted_at=None,
            )
        elif not owned(row, organization_id, user_id):
            raise ValueError("Conversation belongs to someone else")
        return dict(row)

    async def get(conversation_id, *, organization_id, user_id):
        row = rows.get(str(conversation_id))
        return dict(row) if row and owned(row, organization_id, user_id) else None

    async def update(conversation_id, *, organization_id, user_id, **fields):
        row = rows.get(str(conversation_id))
        unknown = set(fields) - _EDITABLE
        if unknown:
            raise ValueError(f"Cannot update {sorted(unknown)}")
        if row is None or not owned(row, organization_id, user_id):
            return None
        row.update(fields)
        return dict(row)

    async def listed(
        *, organization_id, user_id, workflow_id, limit=30, started_only=True
    ):
        found = [
            dict(row)
            for row in rows.values()
            if owned(row, organization_id, user_id)
            and row["workflow_id"] == workflow_id
            and (not started_only or row["title"] or row["harness_version"] == 1)
        ]
        found.sort(key=lambda row: row["last_activity_at"], reverse=True)
        return found[:limit]

    async def opened(workflow_id, *, organization_id, user_id):
        found = await listed(
            organization_id=organization_id,
            user_id=user_id,
            workflow_id=workflow_id,
            started_only=False,
        )
        return next((row for row in found if row["status"] == "open"), None)

    async def close(workflow_id, *, organization_id, user_id, except_id=None):
        for row in rows.values():
            if (
                owned(row, organization_id, user_id)
                and row["workflow_id"] == workflow_id
                and row["status"] == "open"
                and row["id"] != except_id
            ):
                row.update(status="closed", closed_at=datetime.now(UTC))

    async def start(
        workflow_id,
        *,
        conversation_id,
        organization_id,
        user_id,
        harness_version,
        replacing=None,
    ):
        newest = await opened(
            workflow_id, organization_id=organization_id, user_id=user_id
        )
        if newest is not None and newest["id"] != replacing:
            return newest
        await close(workflow_id, organization_id=organization_id, user_id=user_id)
        return await create(
            conversation_id=conversation_id,
            organization_id=organization_id,
            user_id=user_id,
            harness_version=harness_version,
            workflow_id=workflow_id,
        )

    async def get_memory(workflow_id, *, organization_id):
        stored = memory.get((organization_id, workflow_id))
        return deepcopy(stored or {"notes": {}, "checklist": [], "updated_at": None})

    async def save_memory(
        workflow_id, *, organization_id, notes=None, checklist=None, base=None
    ):
        stored = memory.setdefault(
            (organization_id, workflow_id),
            {"notes": {}, "checklist": [], "updated_at": None},
        )
        if base is not None:
            notes = _merged_notes(notes, base.get("notes") or {}, stored["notes"])
            checklist = _merged_checklist(
                checklist, base.get("checklist") or [], stored["checklist"]
            )
        if notes is not None:
            stored["notes"] = notes
        if checklist is not None:
            stored["checklist"] = checklist
        if notes is not None or checklist is not None or base is None:
            stored["updated_at"] = datetime.now(UTC)
        return deepcopy(stored)

    for name, method in {
        "create_builder_conversation": create,
        "start_builder_conversation": start,
        "get_builder_conversation": get,
        "update_builder_conversation": update,
        "list_builder_conversations": listed,
        "open_builder_conversation": opened,
        "close_builder_conversations": close,
        "get_builder_agent_memory": get_memory,
        "save_builder_agent_memory": save_memory,
    }.items():
        monkeypatch.setattr(execution.db_client, name, method)

    async def open_for(user, session_id, workflow_id=None, **fields):
        """A conversation as opening the builder leaves it, before any message."""
        await create(
            conversation_id=str(session_id),
            organization_id=user.selected_organization_id,
            user_id=user.id,
            harness_version=HARNESS_VERSION,
            workflow_id=workflow_id,
        )
        rows[str(session_id)].update(fields)
        return rows[str(session_id)]

    return rows, memory, open_for


@pytest.fixture(name="builder_execution")
async def builder_execution(monkeypatch):
    rows, events, tasks, locked = {}, {}, [], set()

    def matches(row, scope):
        return all(row[key] == value for key, value in scope.items())

    async def admit(*, request, require_conversation=False, **scope):
        key = request["request_id"]
        if key in rows:
            if not matches(rows[key], scope):
                raise ValueError("Request ID belongs to another conversation")
            return rows[key]
        if any(
            matches(row, scope) and row["status"] in execution.ACTIVE
            for row in rows.values()
        ):
            raise BuilderBusy("Already running")
        rows[key] = dict(
            id=key,
            request=request,
            status="queued",
            attempts=0,
            cancel_requested=False,
            **scope,
        )
        events[key] = []
        return rows[key]

    async def get(run_id, **scope):
        row = rows.get(run_id)
        return row if row and matches(row, scope) else None

    async def latest(**scope):
        return next(
            (row for row in reversed(list(rows.values())) if matches(row, scope)), None
        )

    @asynccontextmanager
    async def claim(run_id):
        row = rows.get(run_id)
        if run_id in locked or not row or row["status"] not in execution.ACTIVE:
            yield None
            return
        locked.add(run_id)
        row["attempts"] += 1
        row["status"] = "running"
        try:
            yield dict(row)
        finally:
            locked.remove(run_id)

    async def append(run_id, event, *, status=None):
        events[run_id].append({"seq": len(events[run_id]) + 1, "event": event})
        if status:
            rows[run_id]["status"] = status
        return len(events[run_id])

    async def read(run_id, *, after=0, **scope):
        return (
            [row for row in events.get(run_id, []) if row["seq"] > after][:50]
            if await get(run_id, **scope)
            else []
        )

    async def cancel(run_id, **scope):
        row = await get(run_id, **scope)
        if row and row["status"] in execution.ACTIVE:
            row["cancel_requested"] = True
            return True
        return False

    async def heartbeat(run_id):
        return rows[run_id]["cancel_requested"]

    async def enqueue(run_id):
        tasks.append(asyncio.create_task(execution.execute_builder_run(run_id)))

    for name, method in {
        "admit_builder_run": admit,
        "get_builder_run": get,
        "latest_builder_run": latest,
        "claim_builder_run": claim,
        "append_builder_event": append,
        "builder_run_events": read,
        "cancel_builder_run": cancel,
        "heartbeat_builder_run": heartbeat,
    }.items():
        monkeypatch.setattr(execution.db_client, name, method)
    monkeypatch.setattr(
        execution.db_client,
        "get_user_by_id",
        AsyncMock(
            side_effect=lambda id: SimpleNamespace(id=id, provider_id=f"user-{id}")
        ),
    )
    monkeypatch.setattr(
        execution.db_client,
        "is_user_member_of_organization",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(execution, "enqueue_builder_run", enqueue)
    # Admission requires a Dograh key; these tests stub inference separately.
    monkeypatch.setattr(
        execution, "builder_service_key", AsyncMock(return_value="test-service-key")
    )
    # Product analytics is best-effort and must not reach a network in tests.
    monkeypatch.setattr(execution, "capture_tenant_event", AsyncMock())
    conversations, memory, open_conversation = _conversation_store(monkeypatch)
    yield SimpleNamespace(
        rows=rows,
        events=events,
        tasks=tasks,
        enqueue=enqueue,
        conversations=conversations,
        memory=memory,
        open_conversation=open_conversation,
        analytics=execution.capture_tenant_event,
    )
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
