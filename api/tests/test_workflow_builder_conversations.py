"""Conversations per task on the test database: rollover, history, undo and restore."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import Column, Integer, MetaData, Table, func, inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from api.constants import (
    BUILDER_CHECKPOINT_RETENTION_DAYS,
    BUILDER_CONVERSATION_IDLE_HOURS,
)
from api.db.models import (
    Base,
    BuilderRunEventModel,
    BuilderRunModel,
    CheckpointModel,
)
from api.mcp_server.auth import builder_mcp_user
from api.mcp_server.ts_bridge import parse_code
from api.schemas.workflow_builder import BuilderTurnRequest
from api.services.workflow import builder
from api.services.workflow.builder_runtime import conversations, execution, service
from api.services.workflow.builder_runtime.registry import HARNESS_VERSION
from api.services.workflow.builder_runtime.working_copy import source_revision
from api.tests.support.builder_db import builder_db  # noqa: F401
from api.tests.support.builder_harness import Conversation, ScriptedModel, tool_call
from api.tests.support.workflow_authoring import BRIEF
from api.tests.test_workflow_builder import VALID_CODE
from api.utils.workflow_revision import workflow_revision

MIGRATION = import_module("api.alembic.versions.c41e7a905b3d_builder_conversations")
ROUTES = "/workflow/builder"
IDLE = timedelta(hours=BUILDER_CONVERSATION_IDLE_HOURS)
TRANSCRIPT = [
    {"id": "1", "role": "user", "content": "Change the greeting to be warmer"},
    {
        "id": "2",
        "role": "assistant",
        "content": "The greeting now welcomes callers warmly.",
        "receipt": "Applied 2 edits. Validated. Not tested on a call.",
    },
]


def scope(user) -> dict:
    return {"organization_id": user.selected_organization_id, "user_id": user.id}


def version(number: int) -> dict:
    """Distinct agent definitions, so each save has its own revision."""
    return {"nodes": [], "edges": [], "version": number}


def turn(workflow=None, message: str | None = "Change the greeting", **fields):
    return BuilderTurnRequest(
        request_id=uuid4(),
        workflow_id=workflow.id if workflow else None,
        message=message,
        **fields,
    )


async def conversation(builder_db, user, workflow=None, *, title="", **fields):
    """A stored conversation; one with a title has had its first message."""
    db = builder_db.client
    row = await db.create_builder_conversation(
        conversation_id=str(uuid4()),
        harness_version=fields.pop("harness_version", HARNESS_VERSION),
        workflow_id=workflow.id if workflow else None,
        title=title,
        **scope(user),
    )
    if fields:
        row = await db.update_builder_conversation(row["id"], **scope(user), **fields)
    return row


async def stored(builder_db, user, row_or_id) -> dict | None:
    conversation_id = row_or_id["id"] if isinstance(row_or_id, dict) else row_or_id
    return await builder_db.client.get_builder_conversation(
        str(conversation_id), **scope(user)
    )


async def start_run(builder_db, user, row) -> dict:
    return await builder_db.client.admit_builder_run(
        **scope(user), session_id=row["id"], request={"request_id": str(uuid4())}
    )


async def finish_run(builder_db, run) -> None:
    await builder_db.client.append_builder_event(
        run["id"], {"type": "done"}, status="completed"
    )


async def open_agent(browser, workflow, **params) -> dict:
    response = await browser.post(
        f"{ROUTES}/workflow/{workflow.id}/session", params=params
    )
    assert response.status_code == 200, response.text
    return response.json()


@asynccontextmanager
async def no_checkpoints(*args, **kwargs):
    raise AssertionError("This must be answered without reading a checkpoint")
    yield


@pytest.mark.asyncio
async def test_first_message_on_a_new_agent_session_creates_and_titles_the_conversation(
    builder_db,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(execution, "builder_service_key", AsyncMock(return_value="k"))
    queued = AsyncMock()
    monkeypatch.setattr(execution, "enqueue_builder_run", queued)
    user = await builder_db.user()
    session_id = uuid4()
    request = (
        "Build a receptionist for Riverside Dental that books, changes and "
        "cancels appointments and takes messages for the dentists"
    )
    # Before the first message there is nothing to read, answer or resume.
    for attempt in (
        conversations.get(user, session_id),
        execution.session_with_execution(user, session_id),
        execution.admit_builder_turn(user, session_id, turn(message=None)),
    ):
        with pytest.raises(HTTPException) as missing:
            await attempt
        assert missing.value.status_code == 404
    assert await stored(builder_db, user, session_id) is None

    run = await execution.admit_builder_turn(user, session_id, turn(message=request))
    queued.assert_awaited_once_with(run["id"])
    row = await stored(builder_db, user, session_id)
    assert row["status"] == "open" and row["workflow_id"] is None
    assert row["harness_version"] == HARNESS_VERSION
    # The title is the first request, shortened at a word boundary.
    title = row["title"]
    assert len(title) <= conversations.TITLE_CHARACTERS and title.endswith("…")
    assert request.startswith(title[:-1] + " ")
    # A draft that was never saved exists nowhere else, so it does not expire.
    assert conversations.describe(row)["expires_at"] is None

    await finish_run(builder_db, run)
    await execution.admit_builder_turn(
        user, session_id, turn(message="Also greet callers in Spanish")
    )
    later = await stored(builder_db, user, session_id)
    assert later["title"] == title
    assert later["last_activity_at"] >= row["last_activity_at"]
    # It is history for "no saved agent", and for no agent in particular.
    async with builder_db.browser(user) as browser:
        listed = (await browser.get(f"{ROUTES}/conversations")).json()
    assert [item["id"] for item in listed["conversations"]] == [str(session_id)]


@pytest.mark.asyncio
async def test_opening_an_agent_returns_its_conversation_until_idle_then_a_new_one(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    async with builder_db.browser(user) as browser:
        first = await open_agent(browser, agent)
        first_id = first["id"]
        assert first["messages"] == [] and first["previous"] is None
        assert first["workflow_id"] == agent.id
        assert first["conversation"]["status"] == "open"
        assert first["conversation"]["read_only"] is False
        assert first["conversation"]["title"] == "Untitled conversation"
        assert (
            datetime.fromisoformat(first["conversation"]["expires_at"])
            - datetime.fromisoformat(first["conversation"]["last_activity_at"])
            == IDLE
        )
        # Refreshes and other tabs share it, before and after its first message.
        assert (await open_agent(browser, agent))["id"] == first_id
        await conversations.for_turn(user, first_id, turn(agent))
        again = await open_agent(browser, agent)
        assert again["id"] == first_id
        assert again["conversation"]["title"] == "Change the greeting"

        # Idle past the limit: the next visit starts a new conversation.
        await db.update_builder_conversation(
            first_id,
            **scope(user),
            last_activity_at=datetime.now(UTC) - IDLE - timedelta(minutes=1),
        )
        second = await open_agent(browser, agent)
        second_id = second["id"]
        assert second_id != first_id and second["messages"] == []
        assert second["conversation"]["status"] == "open"
        previous = second["previous"]
        assert previous["id"] == first_id
        assert previous["title"] == "Change the greeting"
        assert previous["status"] == "closed" and previous["read_only"] is True
        assert previous["changes_summary"] == "No changes"
        closed = await stored(builder_db, user, first_id)
        assert closed["status"] == "closed" and closed["closed_at"] is not None

        # An unused conversation is reused, not duplicated, even on request.
        assert (await open_agent(browser, agent))["id"] == second_id
        assert (await open_agent(browser, agent, new="true"))["id"] == second_id
        # Once used, "New conversation" closes it and starts another.
        await conversations.for_turn(
            user, second_id, turn(agent, message="Add a goodbye")
        )
        third = await open_agent(browser, agent, new="true")
        third_id = third["id"]
        assert third_id not in (first_id, second_id)
        assert third["previous"]["id"] == second_id
        assert third["previous"]["title"] == "Add a goodbye"
        assert (await stored(builder_db, user, second_id))["status"] == "closed"

        # An unused conversation that went idle is refreshed in place.
        stale = datetime.now(UTC) - IDLE - timedelta(hours=1)
        await db.update_builder_conversation(
            third_id, **scope(user), last_activity_at=stale
        )
        reopened = await open_agent(browser, agent)
        assert reopened["id"] == third_id
        assert reopened["conversation"]["read_only"] is False
        assert (await stored(builder_db, user, third_id))["last_activity_at"] > stale
    everything = await db.list_builder_conversations(
        **scope(user), workflow_id=agent.id, started_only=False
    )
    assert {row["id"] for row in everything} == {first_id, second_id, third_id}
    assert [row["id"] for row in everything if row["status"] == "open"] == [third_id]


@pytest.mark.asyncio
async def test_a_run_in_progress_keeps_an_idle_conversation(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    idle = datetime.now(UTC) - IDLE - timedelta(hours=2)
    row = await conversation(
        builder_db, user, agent, title="Rewrite the flow", last_activity_at=idle
    )
    run = await start_run(builder_db, user, row)
    async with builder_db.browser(user) as browser:
        # Work in progress outlives the idle limit and a "New conversation" click.
        assert (await open_agent(browser, agent))["id"] == row["id"]
        working = await open_agent(browser, agent, new="true")
        assert working["id"] == row["id"]
        assert working["active_run_id"] == run["id"]
        assert working["run_status"] == "queued"
        # Its own run can still be continued.
        await conversations.for_turn(
            user, row["id"], turn(agent, message=None, checkpoint="saved")
        )
        await db.update_builder_conversation(
            row["id"], **scope(user), last_activity_at=idle
        )
        await finish_run(builder_db, run)
        # With the run finished the conversation has ended.
        with pytest.raises(HTTPException) as ended:
            await conversations.for_turn(user, row["id"], turn(agent))
        assert ended.value.status_code == 409
        fresh = await open_agent(browser, agent)
        assert fresh["id"] != row["id"] and fresh["previous"]["id"] == row["id"]
        assert fresh["active_run_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["closed", "older_version", "idle"])
async def test_an_ended_conversation_refuses_a_turn_with_409(
    builder_db,  # noqa: F811
    monkeypatch,
    ended,
):
    monkeypatch.setattr(execution, "builder_service_key", AsyncMock(return_value="k"))
    queued = AsyncMock()
    monkeypatch.setattr(execution, "enqueue_builder_run", queued)
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    fields = {
        "closed": {"status": "closed", "closed_at": datetime.now(UTC)},
        "older_version": {"harness_version": HARNESS_VERSION - 1},
        "idle": {"last_activity_at": datetime.now(UTC) - IDLE - timedelta(minutes=1)},
    }[ended]
    row = await conversation(builder_db, user, agent, title="Earlier work", **fields)
    async with builder_db.browser(user) as browser:
        for body in (
            {"message": "Carry on"},
            {"checkpoint": "saved"},
            {"skip_questions": True},
        ):
            response = await browser.post(
                f"{ROUTES}/{row['id']}/turn",
                json={"request_id": str(uuid4()), "workflow_id": agent.id, **body},
            )
            assert response.status_code == 409
            assert response.json()["detail"] == conversations.ENDED
        # It stays readable.
        shown = await browser.get(f"{ROUTES}/{row['id']}")
        assert shown.status_code == 200
        assert shown.json()["conversation"]["read_only"] is True
    # Nothing was admitted or queued, and the conversation was not touched.
    queued.assert_not_awaited()
    assert (
        await builder_db.client.latest_builder_run(**scope(user), session_id=row["id"])
        is None
    )
    after = await stored(builder_db, user, row)
    assert after["last_activity_at"] == row["last_activity_at"]
    assert after["title"] == "Earlier work"


@pytest.mark.asyncio
async def test_a_turn_must_name_the_agent_its_conversation_belongs_to(
    builder_db,  # noqa: F811
):
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    other = await builder_db.agent(user, name="Another agent")
    linked = await conversation(builder_db, user, agent, title="Edit the agent")
    long_ago = datetime.now(UTC) - timedelta(days=30)
    draft = await conversation(
        builder_db, user, title="Build an agent", last_activity_at=long_ago
    )
    for row, request, status in (
        (linked, turn(other), 404),
        # The agent was saved from this conversation in another tab.
        (linked, turn(None), 409),
        (draft, turn(agent), 404),
    ):
        with pytest.raises(HTTPException) as refused:
            await conversations.for_turn(user, row["id"], request)
        assert refused.value.status_code == status
    # A turn for an agent never creates the conversation: opening the builder does.
    with pytest.raises(HTTPException) as unopened:
        await conversations.for_turn(user, uuid4(), turn(agent))
    assert unopened.value.status_code == 404
    # A draft with no saved agent is still writable however long it sat.
    admitted = await conversations.for_turn(user, draft["id"], turn(None))
    assert admitted["last_activity_at"] > long_ago
    assert admitted["title"] == "Build an agent"
    assert (await conversations.for_turn(user, linked["id"], turn(agent)))["id"] == (
        linked["id"]
    )


@pytest.mark.asyncio
async def test_other_users_and_organisations_get_404_for_a_conversation_and_its_agent(
    builder_db,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(execution, "builder_service_key", AsyncMock(return_value="k"))
    monkeypatch.setattr(execution, "enqueue_builder_run", AsyncMock())
    db = builder_db.client
    owner = await builder_db.user()
    teammate = await builder_db.user(owner.selected_organization_id)
    outsider = await builder_db.user()
    # The same person, with another of their organisations selected.
    elsewhere = SimpleNamespace(
        id=owner.id,
        provider_id=owner.provider_id,
        selected_organization_id=outsider.selected_organization_id,
    )
    agent = await builder_db.agent(owner, version(0))
    row = await conversation(builder_db, owner, agent, title="Change the greeting")
    # The conversation saved an edit, so undo and restore would otherwise work.
    await db.save_workflow_draft(
        agent.id,
        workflow_definition=version(1),
        expected_workflow_revision=workflow_revision(version(0)),
    )
    await conversations.note_saved(
        owner, row["id"], workflow_id=agent.id, before=version(0), after=version(1)
    )
    await db.save_builder_agent_memory(
        agent.id,
        organization_id=owner.selected_organization_id,
        notes={"purpose": "Front desk"},
    )
    before = await stored(builder_db, owner, row)
    assert conversations.describe(before)["can_undo"]

    path = f"{ROUTES}/{row['id']}"
    for actor in (teammate, outsider, elsewhere):
        async with builder_db.browser(actor) as browser:
            attempts = [
                await browser.get(path),
                await browser.patch(path, json={"title": "Mine now"}),
                await browser.delete(path),
                await browser.post(f"{path}/continue"),
                await browser.post(f"{path}/undo"),
                await browser.post(f"{path}/restore"),
                await browser.post(
                    f"{path}/turn",
                    json={
                        "request_id": str(uuid4()),
                        "workflow_id": agent.id,
                        "checkpoint": "saved",
                    },
                ),
            ]
        assert [response.status_code for response in attempts] == [404] * 7
    # The agent itself is only reachable inside its organisation.
    for actor in (outsider, elsewhere):
        async with builder_db.browser(actor) as browser:
            attempts = [
                await browser.post(f"{ROUTES}/workflow/{agent.id}/session"),
                await browser.get(
                    f"{ROUTES}/conversations", params={"workflow_id": agent.id}
                ),
                await browser.get(f"{ROUTES}/workflow/{agent.id}/memory"),
                await browser.patch(
                    f"{ROUTES}/workflow/{agent.id}/memory",
                    json={"notes": {"purpose": "Taken over"}},
                ),
            ]
        assert [response.status_code for response in attempts] == [404] * 4
    # A teammate builds on the same agent in a conversation of their own, sees
    # none of the owner's history, and shares the agent's notes.
    async with builder_db.browser(teammate) as browser:
        own = await open_agent(browser, agent)
        assert own["id"] != row["id"] and own["previous"] is None
        listed = await browser.get(
            f"{ROUTES}/conversations", params={"workflow_id": agent.id}
        )
        assert listed.json() == {"conversations": []}
        memory = await browser.get(f"{ROUTES}/workflow/{agent.id}/memory")
        assert memory.json()["notes"]["purpose"] == "Front desk"

    # Nothing any of them tried changed the conversation, the agent or its notes.
    assert await stored(builder_db, owner, row) == before
    for actor in (teammate, outsider):
        assert await stored(builder_db, actor, row) is None
    assert (
        await db.get_workflow(agent.id, organization_id=owner.selected_organization_id)
    ).workflow_definition == version(1)
    assert (
        await db.get_builder_agent_memory(
            agent.id, organization_id=owner.selected_organization_id
        )
    )["notes"] == {"purpose": "Front desk"}
    mine = await db.list_builder_conversations(
        **scope(owner), workflow_id=agent.id, started_only=False
    )
    assert [item["id"] for item in mine] == [row["id"]]


@pytest.mark.asyncio
async def test_a_conversation_id_cannot_be_claimed_by_another_user(
    builder_db,  # noqa: F811
):
    owner = await builder_db.user()
    teammate = await builder_db.user(owner.selected_organization_id)
    draft = await conversation(builder_db, owner, title="Build a receptionist")
    # Knowing a session id is not enough to start writing into it.
    with pytest.raises(HTTPException) as refused:
        await conversations.for_turn(teammate, draft["id"], turn(None))
    assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_list_returns_only_the_callers_started_conversations_newest_first(
    builder_db,  # noqa: F811
):
    owner = await builder_db.user()
    teammate = await builder_db.user(owner.selected_organization_id)
    agent = await builder_db.agent(owner)
    other_agent = await builder_db.agent(owner, name="Another agent")
    now = datetime.now(UTC)
    older = await conversation(
        builder_db,
        owner,
        agent,
        title="Change the greeting",
        status="closed",
        closed_at=now - timedelta(days=3),
        last_activity_at=now - timedelta(days=3),
        changes={"edits": 3, "tools_created": 1},
    )
    newer = await conversation(
        builder_db,
        owner,
        agent,
        title="Add a goodbye",
        last_activity_at=now - timedelta(minutes=5),
    )
    # Opened but never used: not history.
    await conversation(builder_db, owner, agent)
    await conversation(builder_db, owner, other_agent, title="A different agent")
    await conversation(builder_db, teammate, agent, title="The teammate's edit")
    draft = await conversation(
        builder_db,
        owner,
        title="Build a florist agent",
        last_activity_at=now - timedelta(days=9),
        changes={"drafts": 1},
    )
    await conversation(builder_db, owner)
    async with builder_db.browser(owner) as browser:
        for_agent = (
            await browser.get(
                f"{ROUTES}/conversations", params={"workflow_id": agent.id}
            )
        ).json()["conversations"]
        without_agent = (await browser.get(f"{ROUTES}/conversations")).json()[
            "conversations"
        ]
    assert [item["id"] for item in for_agent] == [newer["id"], older["id"]]
    assert [item["title"] for item in for_agent] == [
        "Add a goodbye",
        "Change the greeting",
    ]
    assert [(item["status"], item["read_only"]) for item in for_agent] == [
        ("open", False),
        ("closed", True),
    ]
    assert [item["changes_summary"] for item in for_agent] == [
        "No changes",
        "3 edits, 1 tool created",
    ]
    assert all(item["workflow_id"] == agent.id for item in for_agent)
    # With no agent named: the ones whose agent was never saved, still open.
    assert [item["id"] for item in without_agent] == [draft["id"]]
    assert without_agent[0]["status"] == "open"
    assert without_agent[0]["expires_at"] is None
    assert without_agent[0]["changes_summary"] == "1 draft"
    async with builder_db.browser(teammate) as browser:
        theirs = (
            await browser.get(
                f"{ROUTES}/conversations", params={"workflow_id": agent.id}
            )
        ).json()["conversations"]
    assert [item["title"] for item in theirs] == ["The teammate's edit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["closed", "older_version", "idle"])
async def test_an_ended_conversation_is_shown_from_its_stored_transcript(
    builder_db,  # noqa: F811
    monkeypatch,
    ended,
):
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    transcript = [
        {"id": "1", "role": "user", "content": "Build a receptionist"},
        {
            "id": "2:brief",
            "role": "assistant",
            "content": "",
            "card": {"kind": "brief", "brief": BRIEF},
        },
        {
            "id": "3",
            "role": "assistant",
            "content": "Your receptionist is ready to try.",
            "receipt": "Wrote the agent. Validated. Not tested on a call.",
        },
    ]
    fields = {
        "closed": {"status": "closed", "closed_at": datetime.now(UTC)},
        "older_version": {"harness_version": HARNESS_VERSION - 1},
        "idle": {"last_activity_at": datetime.now(UTC) - IDLE - timedelta(minutes=1)},
    }[ended]
    row = await conversation(
        builder_db,
        user,
        agent,
        title="Build a receptionist",
        transcript=transcript,
        changes={"drafts": 1},
        **fields,
    )
    # Its checkpoints may be long gone: the stored transcript is enough.
    monkeypatch.setattr(builder_db.client, "builder_checkpointer", no_checkpoints)
    async with builder_db.browser(user) as browser:
        response = await browser.get(f"{ROUTES}/{row['id']}")
    assert response.status_code == 200, response.text
    session = response.json()
    assert [
        {key: value for key, value in message.items() if value is not None}
        for message in session["messages"]
    ] == transcript
    # Nothing is left to answer, continue or save.
    assert session["pending"] == [] and session["proposal"] is None
    assert session["can_continue"] is False and session["checkpoint"] is None
    assert session["conversation"]["read_only"] is True
    assert session["conversation"]["status"] == "closed"
    assert session["conversation"]["changes_summary"] == "1 draft"
    assert session["changes"] == {"drafts": 1}
    assert session["workflow_id"] == agent.id


@pytest.mark.asyncio
async def test_record_session_stores_transcript_changes_summary_and_agent_memory(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    row = await conversation(builder_db, user, agent, title="Change the greeting")
    transcript = [
        *TRANSCRIPT,
        {"id": "3", "role": "user", "content": "Also add a calculator"},
        {"id": "4", "role": "assistant", "content": "The calculator is ready."},
    ]
    session = {
        "id": row["id"],
        "workflow_id": agent.id,
        "messages": transcript,
        "changes": {"edits": 2, "tools_created": 1},
        "notes": {"purpose": "Front desk for a dental clinic", "decisions": ""},
        "checklist": [
            {
                "id": "a",
                "text": "Connect the booking API",
                "kind": "tool",
                "status": "open",
                "href": "/tools",
            }
        ],
    }
    await conversations.record_session(user, row["id"], session)
    recorded = await stored(builder_db, user, row)
    assert recorded["transcript"] == transcript
    assert recorded["changes"] == {"edits": 2, "tools_created": 1}
    assert recorded["summary"].splitlines() == [
        "First request: Change the greeting to be warmer",
        "Then: Also add a calculator",
        "What changed: 2 edits, 1 tool created.",
        "Last reply: The calculator is ready.",
    ]
    assert recorded["last_activity_at"] >= row["last_activity_at"]
    assert conversations.describe(recorded)["changes_summary"] == (
        "2 edits, 1 tool created"
    )
    # Notes and the checklist belong to the agent, stored without display links.
    memory = await db.get_builder_agent_memory(
        agent.id, organization_id=user.selected_organization_id
    )
    assert memory["notes"]["purpose"] == "Front desk for a dental clinic"
    assert memory["checklist"] == [
        {"id": "a", "text": "Connect the booking API", "kind": "tool", "status": "open"}
    ]
    assert memory["updated_at"] is not None

    # A conversation with no saved agent has a transcript but no agent memory.
    draft = await conversation(builder_db, user, title="Build an agent")
    await conversations.record_session(
        user,
        draft["id"],
        {"messages": TRANSCRIPT, "notes": {"purpose": "Unsaved"}, "checklist": []},
    )
    assert (await stored(builder_db, user, draft))["transcript"] == TRANSCRIPT
    # History is secondary to the turn's own result: recording never fails it.
    await conversations.record_session(user, uuid4(), {"messages": TRANSCRIPT})
    outsider = await builder_db.user()
    foreign = await conversation(builder_db, outsider, title="Elsewhere")
    await conversations.record_session(
        outsider,
        foreign["id"],
        {"workflow_id": agent.id, "messages": [], "notes": {"purpose": "Taken over"}},
    )
    assert (
        await db.get_builder_agent_memory(
            agent.id, organization_id=user.selected_organization_id
        )
    )["notes"]["purpose"] == "Front desk for a dental clinic"


@pytest.mark.asyncio
async def test_continuing_an_agents_conversation_opens_with_its_summary(
    builder_db,  # noqa: F811
    monkeypatch,
):
    user = await builder_db.user()
    agent = await builder_db.agent(user, (await parse_code(VALID_CODE))["workflow"])
    source = await conversation(builder_db, user, agent, title="Change the greeting")
    await conversations.record_session(
        user,
        source["id"],
        {"workflow_id": agent.id, "messages": TRANSCRIPT, "changes": {"edits": 2}},
    )
    summary = (await stored(builder_db, user, source))["summary"]
    assert summary.startswith("First request: Change the greeting to be warmer")
    async with builder_db.browser(user) as browser:
        response = await browser.post(f"{ROUTES}/{source['id']}/continue")
        assert response.status_code == 200, response.text
        continued = response.json()
        # The new conversation is now the agent's open one.
        assert (await open_agent(browser, agent))["id"] == continued["id"]
    assert continued["id"] != source["id"] and continued["messages"] == []
    assert continued["workflow_id"] == agent.id
    assert continued["conversation"]["continued_from"] == source["id"]
    assert continued["conversation"]["status"] == "open"
    assert continued["previous"]["id"] == source["id"]
    assert continued["previous"]["changes_summary"] == "2 edits"
    assert (await stored(builder_db, user, source))["status"] == "closed"

    # Its first turn is handed the old summary, never the old transcript, and
    # reads the source from the agent itself.
    step = AsyncMock(
        return_value={"id": continued["id"], "checkpoint": "done", "pending": []}
    )
    monkeypatch.setattr(builder, "local_step", step)
    events = [
        event
        async for event in builder.builder_turn(
            user, UUID(continued["id"]), turn(agent, message="Make it shorter")
        )
    ]
    assert events[-1]["type"] == "done", events
    body = step.await_args.args[2]
    assert body["previous_summary"] == summary
    assert body["carried_code"] is None
    assert body["current_workflow"]["id"] == agent.id
    assert "Greet the caller." in body["current_workflow"]["code"]
    assert "transcript" not in body and "messages" not in body

    # While the builder is working, a conversation cannot be continued elsewhere.
    run = await start_run(builder_db, user, continued)
    async with builder_db.browser(user) as browser:
        busy = await browser.post(f"{ROUTES}/{continued['id']}/continue")
    assert busy.status_code == 409
    assert (await stored(builder_db, user, continued))["status"] == "open"
    await finish_run(builder_db, run)


async def continue_unsaved_draft(builder_db, monkeypatch, replies):
    """Continue a conversation whose draft was never saved; returns the new turn."""
    user = await builder_db.user()
    source = await conversation(
        builder_db,
        user,
        title="Build a receptionist",
        transcript=[
            {"id": "1", "role": "user", "content": "Build a receptionist"},
            {"id": "2", "role": "assistant", "content": "Your draft is ready."},
        ],
        changes={"drafts": 1},
    )
    # The draft exists only in that conversation's checkpoint.
    await builder_db.checkpoint(
        user,
        source["id"],
        {
            "working_code": VALID_CODE,
            "messages": [HumanMessage(content="Build a receptionist", id="1")],
        },
    )
    async with builder_db.browser(user) as browser:
        response = await browser.post(f"{ROUTES}/{source['id']}/continue")
    assert response.status_code == 200, response.text
    continued = response.json()
    assert continued["workflow_id"] is None
    assert continued["conversation"]["continued_from"] == source["id"]
    assert (await stored(builder_db, user, source))["status"] == "closed"
    builder_db.thread(user, continued["id"])
    model = ScriptedModel(organization_id=1, user_id="1", replies=replies)
    monkeypatch.setattr(service, "BuilderChatModel", lambda **kwargs: model)
    monkeypatch.setattr(
        "api.services.workflow.builder_validation.validate_workflow_tool_name_collisions",
        AsyncMock(return_value=[]),
    )

    latest = {"checkpoint": None}

    async def send(message):
        request = turn(None, message=message, checkpoint=latest["checkpoint"])
        events = [
            event
            async for event in builder.builder_turn(
                user, UUID(continued["id"]), request
            )
        ]
        assert events[-1]["type"] == "done", events
        latest.update(
            [event["session"] for event in events if event["type"] == "session"][-1]
        )
        return dict(latest)

    return model, send


@pytest.mark.asyncio
async def test_continuing_an_unsaved_draft_carries_it_over_and_offers_it_again(
    builder_db,  # noqa: F811
    monkeypatch,
):
    model, send = await continue_unsaved_draft(
        builder_db,
        monkeypatch,
        [
            # Claiming the draft is fine does not make it so.
            AIMessage(content="We left off with a three-step receptionist."),
            tool_call("preview_workflow", {}, "check"),
            AIMessage(content="Your draft is checked and ready to test."),
            AIMessage(content="The second step asks for the caller's name."),
        ],
    )
    session = await send("Carry on with this draft")
    opening = model.seen[0][1].content
    assert "never saved as an agent" in opening
    # The old conversation arrives as a summary, the draft as source.
    assert "<previous_conversation>\nFirst request: Build a receptionist" in opening
    assert "What changed: 1 draft." in opening
    assert f'<source revision="{source_revision(VALID_CODE)}">' in opening
    assert "Ask for the caller's name." in opening
    # The model is told the draft has not been checked in this conversation.
    assert "preview_workflow" in opening
    assert opening.endswith("<user_request>\nCarry on with this draft\n</user_request>")
    # Until it passes its checks the turn cannot end; then it is on offer again.
    assert session["mode"] == "build" and session["workflow_id"] is None
    assert session["proposal"]["code"] == VALID_CODE
    assert len(session["proposal"]["workflow"]["nodes"]) == 3
    replies = [m for m in session["messages"] if m["role"] == "assistant"]
    assert [m["content"] for m in replies] == [
        "Your draft is checked and ready to test."
    ]
    assert replies[0]["receipt"] == "Validated. Not tested on a call."

    # Later turns append: neither the summary nor the source is sent again,
    # and the unsaved draft stays on offer.
    after = await send("What does the second step do?")
    later = model.seen[-1]
    assert later[: len(model.seen[-2])] == model.seen[-2]
    sent = [str(message.content) for message in later[1:]]
    assert sum("<previous_conversation>" in content for content in sent) == 1
    assert sum("<source revision=" in content for content in sent) == 1
    assert sent[-1] == "<user_request>\nWhat does the second step do?\n</user_request>"
    assert after["proposal"]["code"] == VALID_CODE
    assert after["messages"][-1]["receipt"] == "No changes made."


@pytest.mark.asyncio
async def test_rename_and_delete(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    session = builder_db.session
    user = await builder_db.user()
    agent = await builder_db.agent(user, version(0))
    await db.save_builder_agent_memory(
        agent.id,
        organization_id=user.selected_organization_id,
        notes={"purpose": "Front desk"},
    )
    row = await conversation(
        builder_db, user, agent, title="Change the greeting", transcript=TRANSCRIPT
    )
    kept = await conversation(builder_db, user, agent, title="An earlier one")
    thread = await builder_db.uncommitted_checkpoint(user, row["id"])
    kept_thread = await builder_db.uncommitted_checkpoint(user, kept["id"])
    finished = await start_run(builder_db, user, row)
    await finish_run(builder_db, finished)
    kept_run = await start_run(builder_db, user, kept)
    await finish_run(builder_db, kept_run)
    path = f"{ROUTES}/{row['id']}"

    async def events(run) -> int:
        return await session.scalar(
            select(func.count())
            .select_from(BuilderRunEventModel)
            .where(BuilderRunEventModel.run_id == run["id"])
        )

    async with builder_db.browser(user) as browser:
        renamed = await browser.patch(path, json={"title": "  Greeting rework  "})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["conversation"]["title"] == "Greeting rework"
        for title in ("   ", "x" * 201):
            assert (await browser.patch(path, json={"title": title})).status_code == 422
        assert (await stored(builder_db, user, row))["title"] == "Greeting rework"
        listed = await browser.get(
            f"{ROUTES}/conversations", params={"workflow_id": agent.id}
        )
        assert "Greeting rework" in [
            item["title"] for item in listed.json()["conversations"]
        ]

        # A conversation the builder is working in cannot be deleted.
        active = await start_run(builder_db, user, row)
        refused = await browser.delete(path)
        assert refused.status_code == 409
        assert "Stop the builder" in refused.json()["detail"]
        assert await stored(builder_db, user, row) is not None
        assert await builder_db.checkpoint_rows(thread) == 3
        await finish_run(builder_db, active)

        assert (await browser.delete(path)).status_code == 204
        assert (await browser.get(path)).status_code == 404
        assert (await browser.delete(path)).status_code == 404
    # Its transcript, checkpoints and runs are gone.
    assert await stored(builder_db, user, row) is None
    assert await builder_db.checkpoint_rows(thread) == 0
    assert await db.latest_builder_run(**scope(user), session_id=row["id"]) is None
    assert await events(finished) == 0 and await events(active) == 0
    # The other conversation, the agent and its notes are untouched.
    assert (await stored(builder_db, user, kept))["title"] == "An earlier one"
    assert await builder_db.checkpoint_rows(kept_thread) == 3
    assert await events(kept_run) == 1
    workflow = await db.get_workflow(
        agent.id, organization_id=user.selected_organization_id
    )
    assert workflow is not None and workflow.workflow_definition == version(0)
    assert (
        await db.get_builder_agent_memory(
            agent.id, organization_id=user.selected_organization_id
        )
    )["notes"] == {"purpose": "Front desk"}


@pytest.mark.asyncio
async def test_undo_restores_the_previous_draft_and_is_refused_once_the_agent_changed(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    teammate = await builder_db.user(user.selected_organization_id)
    organization_id = user.selected_organization_id
    agent = await builder_db.agent(user, version(0))
    row = await conversation(builder_db, user, agent, title="Change the greeting")
    theirs = await conversation(builder_db, teammate, agent, title="A teammate's edit")
    path = f"{ROUTES}/{row['id']}"

    async def definition():
        return (
            await db.get_workflow(agent.id, organization_id=organization_id)
        ).workflow_definition

    async def builder_saves(before: int, after: int, by=user, into=row):
        """What the end of a builder turn does to the agent and the conversation."""
        await db.save_workflow_draft(
            agent.id,
            workflow_definition=version(after),
            expected_workflow_revision=workflow_revision(version(before)),
        )
        await conversations.note_saved(
            by,
            into["id"],
            workflow_id=agent.id,
            before=version(before),
            after=version(after),
        )

    async def described():
        return conversations.describe(await stored(builder_db, user, row))

    async with builder_db.browser(user) as browser:
        # Before the conversation saved anything there is nothing to undo.
        assert not (await described())["can_undo"]
        nothing = await browser.post(f"{path}/undo")
        assert nothing.status_code == 409
        assert nothing.json()["detail"] == "There is no builder edit to undo."

        await builder_saves(0, 1)
        await builder_saves(1, 2)
        assert (await described())["can_undo"]
        undone = await browser.post(f"{path}/undo")
        assert undone.status_code == 200, undone.text
        assert undone.json() == {"workflow_id": agent.id}
        # Undo takes back the latest save only.
        assert await definition() == version(1)
        assert (await db.get_draft_version(agent.id)).workflow_json == version(1)
        assert not (await described())["can_undo"]
        assert (await browser.post(f"{path}/undo")).status_code == 409
        assert await definition() == version(1)

        # While the builder is working the agent is not changed under it.
        await builder_saves(1, 3)
        run = await start_run(builder_db, user, row)
        busy = await browser.post(f"{path}/undo")
        assert busy.status_code == 409 and "Stop the builder" in busy.json()["detail"]
        assert await definition() == version(3)
        await finish_run(builder_db, run)

        # Once the agent changed after the edit, on the canvas or by a
        # teammate, undoing would discard that work.
        await builder_saves(3, 4, by=teammate, into=theirs)
        stale = await browser.post(f"{path}/undo")
        assert stale.status_code == 409
        assert "can no longer be undone" in stale.json()["detail"]
        assert await definition() == version(4)
    # An undo makes every conversation read the agent again on its next turn.
    async with builder_db.browser(teammate) as browser:
        assert (await browser.post(f"{ROUTES}/{theirs['id']}/undo")).status_code == 200
    assert await definition() == version(3)
    for owner, item in ((user, row), (teammate, theirs)):
        after = await stored(builder_db, owner, item)
        assert after["end_revision"] is None and after["undo_definition"] is None


@pytest.mark.asyncio
async def test_restore_saves_the_agent_as_it_was_before_the_conversation(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    organization_id = user.selected_organization_id
    agent = await builder_db.agent(user, version(0))
    row = await conversation(builder_db, user, agent, title="Rework the flow")
    untouched = await conversation(builder_db, user, agent, title="Just a question")
    for before, after in ((0, 1), (1, 2)):
        await db.save_workflow_draft(
            agent.id,
            workflow_definition=version(after),
            expected_workflow_revision=workflow_revision(version(before)),
        )
        await conversations.note_saved(
            user,
            row["id"],
            workflow_id=agent.id,
            before=version(before),
            after=version(after),
        )
    saved = await stored(builder_db, user, row)
    assert saved["start_definition"] == version(0)
    assert saved["start_revision"] == workflow_revision(version(0))
    assert conversations.describe(saved)["can_restore"]
    # The user published the builder's work and kept editing on the canvas.
    published = await db.publish_workflow_draft(agent.id)
    await db.save_workflow_draft(agent.id, workflow_definition=version(3))
    async with builder_db.browser(user) as browser:
        run = await start_run(builder_db, user, row)
        busy = await browser.post(f"{ROUTES}/{row['id']}/restore")
        assert busy.status_code == 409
        await finish_run(builder_db, run)

        restored = await browser.post(f"{ROUTES}/{row['id']}/restore")
        assert restored.status_code == 200, restored.text
        assert restored.json() == {"workflow_id": agent.id}
        # A conversation that did not change the agent has nothing to restore.
        nothing = await browser.post(f"{ROUTES}/{untouched['id']}/restore")
        assert nothing.status_code == 409
        assert nothing.json()["detail"] == "This conversation did not change the agent."
        assert not conversations.describe(untouched)["can_restore"]
    # The start is saved as the draft; the published version is kept.
    workflow = await db.get_workflow(agent.id, organization_id=organization_id)
    assert workflow.workflow_definition == version(0)
    draft = await db.get_draft_version(agent.id)
    assert draft.workflow_json == version(0) and draft.status == "draft"
    assert workflow.released_definition.id == published.id
    assert workflow.released_definition.workflow_json == version(2)


@pytest.mark.asyncio
async def test_saving_a_new_agent_moves_its_conversation_into_the_agents_history(
    builder_db,  # noqa: F811
):
    user = await builder_db.user()
    row = await conversation(builder_db, user, title="Build a receptionist")
    agent = await builder_db.agent(user, version(0))
    await conversations.note_saved(
        user, row["id"], workflow_id=agent.id, before=None, after=version(0)
    )
    linked = conversations.describe(await stored(builder_db, user, row))
    assert linked["workflow_id"] == agent.id
    # Creating the agent is not an edit: there is nothing to undo or restore.
    assert not linked["can_undo"] and not linked["can_restore"]
    assert linked["expires_at"] is not None
    assert [item["id"] for item in await conversations.list_for(user, agent.id)] == [
        row["id"]
    ]
    assert await conversations.list_for(user, None) == []
    # The agent's builder now opens on that conversation.
    assert (await conversations.open_for_workflow(user, agent.id))["id"] == row["id"]
    # A turn that still names no agent is told the agent was saved.
    with pytest.raises(HTTPException) as saved:
        await conversations.for_turn(user, row["id"], turn(None))
    assert saved.value.status_code == 409 and "saved" in saved.value.detail


@pytest.mark.asyncio
async def test_memory_routes_read_edit_notes_and_toggle_checklist_items(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    teammate = await builder_db.user(user.selected_organization_id)
    outsider = await builder_db.user()
    organization_id = user.selected_organization_id
    agent = await builder_db.agent(user)
    path = f"{ROUTES}/workflow/{agent.id}/memory"
    async with builder_db.browser(user) as browser:
        assert (await browser.get(path)).json() == {
            "notes": {"purpose": "", "decisions": "", "findings": ""},
            "checklist": [],
        }
        # What a builder turn leaves behind.
        await db.save_builder_agent_memory(
            agent.id,
            organization_id=organization_id,
            notes={"purpose": "Front desk for a dental clinic"},
            checklist=[
                {
                    "id": "a",
                    "text": "Connect the booking API",
                    "kind": "tool",
                    "status": "open",
                },
                {
                    "id": "b",
                    "text": "Buy a phone number",
                    "kind": "telephony",
                    "status": "open",
                },
                {
                    "id": "c",
                    "text": "Decide opening hours",
                    "kind": "other",
                    "status": "done",
                },
            ],
        )
        memory = (await browser.get(path)).json()
        assert memory["notes"]["purpose"] == "Front desk for a dental clinic"
        # Each item links to where it is resolved, when there is one place.
        assert [(i["id"], i["status"], i["href"]) for i in memory["checklist"]] == [
            ("a", "open", "/tools"),
            ("b", "open", "/telephony-configurations"),
            ("c", "done", None),
        ]

        edited = await browser.patch(
            path,
            json={
                "notes": {
                    "purpose": "  Front desk for Riverside Dental  ",
                    "decisions": "Never quote prices",
                }
            },
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["notes"] == {
            "purpose": "Front desk for Riverside Dental",
            "decisions": "Never quote prices",
            "findings": "",
        }
        assert edited.json()["checklist"] == memory["checklist"]
        # A section the request leaves out keeps its text.
        partial = await browser.patch(
            path, json={"notes": {"findings": "Callers ask for Sunday hours"}}
        )
        assert partial.json()["notes"] == {
            "purpose": "Front desk for Riverside Dental",
            "decisions": "Never quote prices",
            "findings": "Callers ask for Sunday hours",
        }
        # Notes hold 2,000 characters in total, not per section.
        within = {"purpose": "p" * 1200, "decisions": "d" * 500, "findings": "f" * 300}
        assert (await browser.patch(path, json={"notes": within})).status_code == 200
        for notes in (
            {**within, "findings": "f" * 301},
            {"purpose": "p" * 2001},
            {"purpose": "Fine", "secrets": "not a section"},
        ):
            assert (await browser.patch(path, json={"notes": notes})).status_code == 422
        assert (await browser.get(path)).json()["notes"] == within

        ticked = await browser.patch(
            path, json={"checklist": {"a": "done", "c": "open"}}
        )
        assert ticked.status_code == 200, ticked.text
        assert [(i["id"], i["status"]) for i in ticked.json()["checklist"]] == [
            ("a", "done"),
            ("b", "open"),
            ("c", "open"),
        ]
        assert ticked.json()["notes"] == within
        for body, status in (
            ({"checklist": {"missing": "done"}}, 404),
            ({"checklist": {"b": "later"}}, 422),
            ({"checklist": {"b": "done"}, "extra": True}, 422),
        ):
            assert (await browser.patch(path, json=body)).status_code == status
    stored_memory = await db.get_builder_agent_memory(
        agent.id, organization_id=organization_id
    )
    assert [(i["id"], i["status"]) for i in stored_memory["checklist"]] == [
        ("a", "done"),
        ("b", "open"),
        ("c", "open"),
    ]
    assert all("href" not in item for item in stored_memory["checklist"])
    # Notes belong to the agent: a teammate reads and edits the same ones.
    async with builder_db.browser(teammate) as browser:
        assert (await browser.get(path)).json()["notes"] == within
        shared = await browser.patch(path, json={"checklist": {"b": "done"}})
        assert shared.status_code == 200
    async with builder_db.browser(outsider) as browser:
        assert (await browser.get(path)).status_code == 404
        taken = await browser.patch(path, json={"notes": {"purpose": "Taken over"}})
        assert taken.status_code == 404
    final = await db.get_builder_agent_memory(agent.id, organization_id=organization_id)
    assert final["notes"] == within
    assert await db.get_builder_agent_memory(
        agent.id, organization_id=outsider.selected_organization_id
    ) == {"notes": {}, "checklist": [], "updated_at": None}
    with pytest.raises(ValueError):
        await db.save_builder_agent_memory(
            agent.id,
            organization_id=outsider.selected_organization_id,
            notes={"purpose": "Taken over"},
        )


@pytest.mark.asyncio
async def test_a_session_from_before_conversations_existed_is_adopted_when_first_listed(
    builder_db,  # noqa: F811
    monkeypatch,
):
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    closed_at = datetime.now(UTC) - timedelta(days=12)
    # What the migration leaves for a session of the previous builder.
    row = await conversation(
        builder_db,
        user,
        agent,
        harness_version=1,
        status="closed",
        closed_at=closed_at,
        last_activity_at=closed_at,
    )
    unreadable = await conversation(
        builder_db,
        user,
        agent,
        harness_version=1,
        status="closed",
        closed_at=closed_at,
        last_activity_at=closed_at - timedelta(days=1),
    )
    await builder_db.checkpoint(
        user,
        row["id"],
        {
            "phase": "complete",
            "messages": [
                HumanMessage(
                    content="Build a receptionist for a dental clinic", id="1"
                ),
                AIMessage(content="Your receptionist is ready to try.", id="2"),
                HumanMessage(content="Make the greeting friendlier", id="3"),
                AIMessage(content="The greeting is friendlier now.", id="4"),
            ],
            "candidate": {"code": "old source"},
        },
    )
    assert row["title"] == "" and row["transcript"] is None
    async with builder_db.browser(user) as browser:
        listed = (
            await browser.get(
                f"{ROUTES}/conversations", params={"workflow_id": agent.id}
            )
        ).json()["conversations"]
        # Its title and transcript were built from the checkpoint, once.
        assert [(item["id"], item["title"]) for item in listed] == [
            (row["id"], "Build a receptionist for a dental clinic"),
            (unreadable["id"], "Earlier conversation"),
        ]
        assert all(item["read_only"] and item["status"] == "closed" for item in listed)
        adopted = await stored(builder_db, user, row)
        assert [(m["role"], m["content"]) for m in adopted["transcript"]] == [
            ("user", "Build a receptionist for a dental clinic"),
            ("assistant", "Your receptionist is ready to try."),
            ("user", "Make the greeting friendlier"),
            ("assistant", "The greeting is friendlier now."),
        ]
        assert adopted["summary"].splitlines()[0] == (
            "First request: Build a receptionist for a dental clinic"
        )
        assert adopted["status"] == "closed" and adopted["harness_version"] == 1
        # A session whose checkpoint is missing is still listed, and empty.
        assert (await stored(builder_db, user, unreadable))["transcript"] == []

        # From now on it is shown without its checkpoint, and never resumed.
        monkeypatch.setattr(builder_db.client, "builder_checkpointer", no_checkpoints)
        again = (
            await browser.get(
                f"{ROUTES}/conversations", params={"workflow_id": agent.id}
            )
        ).json()["conversations"]
        assert again == listed
        shown = (await browser.get(f"{ROUTES}/{row['id']}")).json()
        assert [m["content"] for m in shown["messages"]] == [
            m["content"] for m in adopted["transcript"]
        ]
        assert shown["conversation"]["read_only"] is True and shown["pending"] == []
    with pytest.raises(HTTPException) as ended:
        await conversations.for_turn(user, row["id"], turn(agent))
    assert ended.value.status_code == 409


@pytest.mark.asyncio
async def test_the_model_reads_only_this_agents_past_conversations_of_this_user(
    builder_db,  # noqa: F811
):
    user = await builder_db.user()
    teammate = await builder_db.user(user.selected_organization_id)
    agent = await builder_db.agent(user)
    other_agent = await builder_db.agent(user, name="Another agent")
    past = await conversation(
        builder_db,
        user,
        agent,
        title="Change the greeting",
        status="closed",
        closed_at=datetime.now(UTC),
    )
    await conversations.record_session(
        user,
        past["id"],
        {"workflow_id": agent.id, "messages": TRANSCRIPT, "changes": {"edits": 2}},
    )
    elsewhere = await conversation(builder_db, user, other_agent, title="Other agent")
    theirs = await conversation(builder_db, teammate, agent, title="Teammate's work")
    current = await conversation(builder_db, user, agent, title="What changed?")

    def read(call_id, **arguments):
        return tool_call("read_past_conversation", arguments, call_id)

    chat = Conversation(
        [
            read("list"),
            read("page", conversation_id=past["id"], limit=40),
            read("other-agent", conversation_id=elsewhere["id"]),
            read("other-user", conversation_id=theirs["id"]),
            read("invalid", conversation_id="last week's"),
            AIMessage(content="Last time the greeting was made warmer."),
        ]
    )
    chat.session = UUID(current["id"])
    token = builder_mcp_user.set(user)
    try:
        await chat.step(
            message="What did we change last time?",
            current_workflow={"id": agent.id, "revision": "r1", "code": VALID_CODE},
        )
    finally:
        builder_mcp_user.reset(token)
    import json

    listed, page, *refused = [
        json.loads(message.content) for message in chat.model.tool_results()
    ]
    # Titles and summaries only, without the conversation the model is in.
    assert [item["id"] for item in listed["conversations"]] == [past["id"]]
    assert listed["conversations"][0]["title"] == "Change the greeting"
    assert listed["conversations"][0]["changed"] == "2 edits"
    assert listed["conversations"][0]["summary"].startswith("First request:")
    # A transcript comes in bounded parts and is labelled as data.
    assert page["title"] == "Change the greeting"
    assert page["content"].startswith(
        '<untrusted_data source="read_past_conversation">'
    )
    assert "user: Change the greeting to be warmer"[:40] in page["content"]
    assert page["next_offset"] == 40 and page["characters"] > 40
    assert [item["error_code"] for item in refused] == ["unknown_conversation"] * 3
    assert all(TRANSCRIPT[1]["content"] not in str(item) for item in refused)
    # Without the signed-in user there is nothing to read.
    assert (
        await conversations.past_conversations(workflow_id=agent.id, current_id=None)
    )["error_kind"] == "fatal"


@pytest.mark.asyncio
async def test_expired_checkpoints_are_deleted_only_for_long_closed_conversations_with_a_transcript(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    now = datetime.now(UTC)
    long_ago = now - timedelta(days=BUILDER_CHECKPOINT_RETENTION_DAYS + 5)
    recently = now - timedelta(days=BUILDER_CHECKPOINT_RETENTION_DAYS - 5)
    closed = {"status": "closed", "transcript": TRANSCRIPT}
    rows = {
        "expired": await conversation(
            builder_db, user, agent, title="Old", closed_at=long_ago, **closed
        ),
        # The checkpoint is the only copy of a conversation never adopted.
        "no_transcript": await conversation(
            builder_db, user, agent, status="closed", closed_at=long_ago
        ),
        "recent": await conversation(
            builder_db, user, agent, title="Recent", closed_at=recently, **closed
        ),
        "open": await conversation(
            builder_db,
            user,
            title="Still open",
            transcript=TRANSCRIPT,
            last_activity_at=long_ago,
        ),
        # A draft that was never saved as an agent exists nowhere else, and
        # continuing the conversation reads it from the checkpoint.
        "unsaved_draft": await conversation(
            builder_db,
            user,
            title="Build an agent",
            closed_at=long_ago,
            changes={"drafts": 1},
            **closed,
        ),
        # A conversation with no agent and no draft has nothing to carry over.
        "no_agent": await conversation(
            builder_db, user, title="A question", closed_at=long_ago, **closed
        ),
    }
    threads = {
        name: await builder_db.uncommitted_checkpoint(user, row["id"])
        for name, row in rows.items()
    }
    assert await conversations.sweep_checkpoints() == 2
    assert {
        name: await builder_db.checkpoint_rows(thread)
        for name, thread in threads.items()
    } == {
        "expired": 0,
        "no_transcript": 3,
        "recent": 3,
        "open": 3,
        "unsaved_draft": 3,
        "no_agent": 0,
    }
    expired = await stored(builder_db, user, rows["expired"])
    assert expired["checkpoints_deleted_at"] is not None
    # The conversation itself is kept and still readable.
    assert expired["transcript"] == TRANSCRIPT and expired["title"] == "Old"
    for name in ("no_transcript", "recent", "open", "unsaved_draft"):
        kept = await stored(builder_db, user, rows[name])
        assert kept["checkpoints_deleted_at"] is None
    # Each conversation is swept once.
    assert await conversations.sweep_checkpoints() == 0
    assert await db.expire_builder_checkpoints(closed_before=now) == 1
    assert await builder_db.checkpoint_rows(threads["recent"]) == 0


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------

TABLES = {"workflow_builder_conversations", "workflow_builder_agent_memory"}


def migrate(connection, direction):
    with Operations.context(MigrationContext.configure(connection)):
        getattr(MIGRATION, direction)()


@pytest.fixture
async def before_conversations(test_engine):
    """A schema as it was before the migration, with the tables its data step reads."""
    schema = f"builder_conversation_test_{uuid4().hex}"
    async with test_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        test_engine.url,
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as connection:
            for statement in (
                "CREATE TABLE organizations (id INTEGER PRIMARY KEY)",
                "CREATE TABLE users (id INTEGER PRIMARY KEY)",
                "CREATE TABLE workflows (id INTEGER PRIMARY KEY, workflow_uuid"
                " VARCHAR NOT NULL, organization_id INTEGER, user_id INTEGER)",
                "CREATE TABLE workflow_definitions (id INTEGER PRIMARY KEY,"
                " workflow_id INTEGER, extra_metadata JSON NOT NULL DEFAULT '{}')",
                "INSERT INTO organizations VALUES (1), (2)",
                "INSERT INTO users VALUES (3), (4)",
            ):
                await connection.execute(text(statement))
            await connection.run_sync(CheckpointModel.__table__.create)
            await connection.run_sync(BuilderRunModel.__table__.create)
        yield engine
    finally:
        await engine.dispose()
        async with test_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.mark.asyncio
async def test_migration_matches_models_and_downgrades_cleanly(before_conversations):
    def check(connection):
        def included(obj, name, *args):
            return (
                name in TABLES
                if obj.__class__.__name__ == "Table"
                else getattr(getattr(obj, "table", None), "name", None) in TABLES
            )

        def diff():
            metadata = MetaData()
            for name in ("organizations", "users", "workflows"):
                Table(name, metadata, Column("id", Integer, primary_key=True))
            for name in TABLES:
                Base.metadata.tables[name].to_metadata(metadata)
            return compare_metadata(
                MigrationContext.configure(
                    connection,
                    opts={"include_object": included, "compare_server_default": True},
                ),
                metadata,
            )

        def tables():
            return TABLES & set(inspect(connection).get_table_names())

        migrate(connection, "upgrade")
        assert tables() == TABLES
        assert diff() == []
        migrate(connection, "downgrade")
        # Only its own tables go; what it read from is left alone.
        assert tables() == set()
        assert {"checkpoints", "workflow_builder_runs", "workflows"} <= set(
            inspect(connection).get_table_names()
        )
        migrate(connection, "upgrade")
        assert diff() == []

    async with before_conversations.begin() as connection:
        await connection.run_sync(check)


@pytest.mark.asyncio
async def test_migration_turns_each_existing_session_into_one_closed_conversation(
    before_conversations,
):
    linked, unsaved, legacy, foreign = (str(uuid4()) for _ in range(4))
    first_run = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
    last_run = datetime(2026, 11, 20, 17, 30, tzinfo=UTC)

    async def insert(connection, statement, **values):
        await connection.execute(text(statement), values)

    async def checkpoint(connection, thread, checkpoint_id="one", namespace=""):
        await insert(
            connection,
            "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id,"
            " checkpoint) VALUES (:thread, :namespace, :id, '{}')",
            thread=thread,
            namespace=namespace,
            id=checkpoint_id,
        )

    async def workflow(connection, workflow_id, organization_id, uuid, *metadata):
        await insert(
            connection,
            "INSERT INTO workflows VALUES (:id, :uuid, :organization_id, 3)",
            id=workflow_id,
            uuid=uuid,
            organization_id=organization_id,
        )
        for index, value in enumerate(metadata):
            await insert(
                connection,
                "INSERT INTO workflow_definitions VALUES"
                " (:id, :workflow_id, CAST(:metadata AS json))",
                id=workflow_id * 10 + index,
                workflow_id=workflow_id,
                metadata=value,
            )

    async with before_conversations.begin() as connection:
        # A session whose agent's first version points at it. It has several
        # checkpoints, a subgraph namespace and two runs.
        for checkpoint_id in ("one", "two", "three"):
            await checkpoint(
                connection, f"workflow-builder:1:3:{linked}", checkpoint_id
            )
        await checkpoint(
            connection, f"workflow-builder:1:3:{linked}", namespace="tools:1"
        )
        await workflow(
            connection,
            10,
            1,
            str(uuid4()),
            f'{{"version_name": "First", "builder_sessions": {{"3": "{linked}"}}}}',
            "{}",
        )
        for run_id, created, updated in (
            (str(uuid4()), first_run, first_run + timedelta(minutes=4)),
            (str(uuid4()), last_run - timedelta(minutes=9), last_run),
        ):
            await insert(
                connection,
                "INSERT INTO workflow_builder_runs (id, organization_id, user_id,"
                " session_id, request, status, created_at, updated_at) VALUES"
                " (:id, 1, 3, :session, '{}', 'completed', :created, :updated)",
                id=run_id,
                session=linked,
                created=created,
                updated=updated,
            )
        # A session that never saved an agent.
        await checkpoint(connection, f"workflow-builder:1:3:{unsaved}")
        # An agent saved before sessions were linked: its UUID is derived from
        # the session that built it.
        await checkpoint(connection, f"workflow-builder:1:4:{legacy}")
        await workflow(
            connection,
            11,
            1,
            str(uuid5(NAMESPACE_URL, f"dograh-builder:1:4:{legacy}")),
            '{"builder_sessions": null}',
        )
        # The same session id named by an agent of another organisation.
        await checkpoint(connection, f"workflow-builder:1:3:{foreign}")
        await workflow(
            connection,
            20,
            2,
            str(uuid4()),
            f'{{"builder_sessions": {{"3": "{foreign}"}}}}',
        )
        # Threads that are not a builder session of a known organisation and user.
        for thread in (
            f"workflow-builder:99:3:{uuid4()}",
            f"workflow-builder:1:77:{uuid4()}",
            "workflow-builder:1:3:not-a-session",
            f"another-graph:1:3:{uuid4()}",
        ):
            await checkpoint(connection, thread)
        await connection.run_sync(migrate, "upgrade")
        rows = {
            row["id"]: row
            for row in (
                await connection.execute(
                    text("SELECT * FROM workflow_builder_conversations")
                )
            ).mappings()
        }
        assert set(rows) == {linked, unsaved, legacy, foreign}
        for row in rows.values():
            # Read-only from the start; the transcript is built when first listed.
            assert row["status"] == "closed" and row["closed_at"] is not None
            assert row["harness_version"] == 1
            assert row["title"] == "" and row["transcript"] is None
            assert row["changes"] == {} and row["checkpoints_deleted_at"] is None
        assert (
            rows[linked]["organization_id"],
            rows[linked]["user_id"],
            rows[linked]["workflow_id"],
        ) == (1, 3, 10)
        assert rows[linked]["created_at"] == first_run
        assert rows[linked]["last_activity_at"] == last_run
        assert rows[unsaved]["workflow_id"] is None
        assert (rows[legacy]["user_id"], rows[legacy]["workflow_id"]) == (4, 11)
        # A conversation is never linked to another organisation's agent.
        assert rows[foreign]["workflow_id"] is None
        # Checkpoints stay until retention removes them.
        assert await connection.scalar(text("SELECT count(*) FROM checkpoints")) == 11


@pytest.fixture
def production_sessions(async_session):
    """Sessions that expire rows on commit, as the application's do.

    The shared test session keeps rows readable after a commit. Production
    sessions do not: reading a row after its commit fails there, so code that
    passes here can still fail for every user.
    """
    async_session.sync_session.expire_on_commit = True
    yield
    async_session.sync_session.expire_on_commit = False


async def test_conversation_storage_works_when_commit_expires_rows(
    builder_db, db_session, production_sessions
):
    user = await builder_db.user()
    # Copy what the test needs now: the first commit expires these rows too.
    actor = SimpleNamespace(
        id=user.id,
        provider_id=user.provider_id,
        selected_organization_id=user.selected_organization_id,
    )
    scope = {"organization_id": actor.selected_organization_id, "user_id": actor.id}
    workflow_id = (await builder_db.agent(user)).id
    conversation_id = str(uuid4())

    created = await db_session.create_builder_conversation(
        conversation_id=conversation_id, harness_version=HARNESS_VERSION, **scope
    )
    assert created["id"] == conversation_id and created["status"] == "open"
    # A second create returns the same row instead of failing.
    again = await db_session.create_builder_conversation(
        conversation_id=conversation_id, harness_version=HARNESS_VERSION, **scope
    )
    assert again["created_at"] == created["created_at"]

    updated = await db_session.update_builder_conversation(
        conversation_id,
        **scope,
        title="Change the greeting",
        workflow_id=workflow_id,
        changes={"edits": 2},
        transcript=[{"id": "1", "role": "user", "content": "Change the greeting"}],
    )
    assert updated["title"] == "Change the greeting"
    assert updated["workflow_id"] == workflow_id and updated["changes"] == {"edits": 2}

    # The service layer on top of it, as a turn and the routes use it.
    admitted = await conversations.for_turn(
        actor,
        UUID(conversation_id),
        turn(SimpleNamespace(id=workflow_id), message="And the goodbye"),
    )
    assert admitted["title"] == "Change the greeting"
    await conversations.record_session(
        actor,
        conversation_id,
        {
            "workflow_id": workflow_id,
            "messages": updated["transcript"],
            "changes": {"edits": 3},
            "notes": {"purpose": "Front desk"},
            "checklist": [],
        },
    )
    listed = await conversations.list_for(actor, workflow_id)
    assert [(item["title"], item["changes_summary"]) for item in listed] == [
        ("Change the greeting", "3 edits")
    ]
    memory = await conversations.update_memory(
        actor,
        workflow_id,
        notes={"purpose": "Front desk", "decisions": "No prices", "findings": ""},
    )
    assert memory["notes"]["decisions"] == "No prices"
    opened = await conversations.open_for_workflow(actor, workflow_id, new=True)
    assert opened["id"] != conversation_id
    assert (await conversations.previous_for(actor, opened))["id"] == conversation_id
    continued = await conversations.continue_from(actor, conversation_id)
    assert continued["continued_from"] == conversation_id
    assert (await conversations.rename(actor, conversation_id, "Greeting"))[
        "title"
    ] == "Greeting"
    await conversations.delete(actor, conversation_id)
    assert await db_session.get_builder_conversation(conversation_id, **scope) is None


def checklist_item(item_id: str, text: str, status: str = "open") -> dict:
    return {"id": item_id, "text": text, "kind": "tool", "status": status}


@pytest.mark.asyncio
async def test_two_tabs_opening_an_agent_at_once_share_one_conversation(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    agent = await builder_db.agent(user)

    async def start(replacing=None, owner=user):
        return await db.start_builder_conversation(
            agent.id,
            conversation_id=str(uuid4()),
            harness_version=HARNESS_VERSION,
            replacing=replacing,
            **scope(owner),
        )

    # Both tabs found no conversation. The second is given the first's.
    first = await start()
    assert first["status"] == "open" and first["workflow_id"] == agent.id
    assert (await start())["id"] == first["id"]
    # Two "New conversation" clicks that both saw the first one.
    second = await start(first["id"])
    assert second["id"] != first["id"]
    assert (await start(first["id"]))["id"] == second["id"]
    assert (await stored(builder_db, user, first))["status"] == "closed"
    rows = await db.list_builder_conversations(
        **scope(user), workflow_id=agent.id, started_only=False
    )
    assert [row["id"] for row in rows if row["status"] == "open"] == [second["id"]]
    # Someone in another organisation cannot open a conversation on it.
    with pytest.raises(ValueError, match="Workflow not found"):
        await start(owner=await builder_db.user())


@pytest.mark.asyncio
async def test_a_turn_writes_only_the_notes_and_checklist_items_it_changed(
    builder_db,  # noqa: F811
    monkeypatch,
):
    db = builder_db.client
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    organization = {"organization_id": user.selected_organization_id}
    began_with = {
        "notes": {"purpose": "Front desk", "decisions": "Never quote prices"},
        "checklist": [
            checklist_item("a", "Connect the booking API"),
            checklist_item("b", "Add a phone number"),
        ],
    }
    await db.save_builder_agent_memory(agent.id, **organization, **began_with)
    row = await conversation(builder_db, user, agent, title="Change the greeting")
    # While the turn ran, a teammate rewrote a note, ticked an item, added one.
    await db.save_builder_agent_memory(
        agent.id,
        **organization,
        notes={"purpose": "Front desk", "decisions": "Quote prices from the sheet"},
        checklist=[
            checklist_item("a", "Connect the booking API", "done"),
            checklist_item("b", "Add a phone number"),
            checklist_item("c", "Record a greeting"),
        ],
    )
    monkeypatch.setattr(
        conversations, "_memory_base", AsyncMock(return_value=began_with)
    )
    # The turn added a finding and resolved the other item. The session is as
    # the interface gets it: every note section, and display links on items.
    await conversations.record_session(
        user,
        row["id"],
        {
            "workflow_id": agent.id,
            "messages": TRANSCRIPT,
            "notes": {
                "purpose": "Front desk",
                "decisions": "Never quote prices",
                "findings": "Callers ask for Sunday hours",
            },
            "checklist": [
                {**checklist_item("a", "Connect the booking API"), "href": "/tools"},
                {**checklist_item("b", "Add a phone number", "done"), "href": None},
            ],
        },
    )
    memory = await db.get_builder_agent_memory(agent.id, **organization)
    assert memory["notes"] == {
        "purpose": "Front desk",
        "decisions": "Quote prices from the sheet",
        "findings": "Callers ask for Sunday hours",
    }
    assert memory["checklist"] == [
        checklist_item("a", "Connect the booking API", "done"),
        checklist_item("b", "Add a phone number", "done"),
        checklist_item("c", "Record a greeting"),
    ]

    # A turn that changed neither writes nothing at all.
    unchanged = {"notes": memory["notes"], "checklist": memory["checklist"]}
    monkeypatch.setattr(
        conversations, "_memory_base", AsyncMock(return_value=unchanged)
    )
    await conversations.record_session(
        user,
        row["id"],
        {"workflow_id": agent.id, "messages": TRANSCRIPT, **unchanged},
    )
    after = await db.get_builder_agent_memory(agent.id, **organization)
    assert after == memory


@pytest.mark.asyncio
async def test_a_turn_remembers_the_notes_and_checklist_it_started_from(
    builder_db,  # noqa: F811
):
    stored_memory = {
        "notes": {"purpose": "New"},
        "checklist": [checklist_item("a", "Connect the booking API", "done")],
    }
    request = SimpleNamespace(
        current_workflow=None,
        carried_code=None,
        previous_summary=None,
        capability=None,
        message="Hello",
        memory=stored_memory,
    )
    assert service._first_turn(uuid4(), request, set())["memory_base"] == stored_memory
    earlier = {"notes": {"purpose": "Old"}, "checklist": [], "mode": "assist"}
    assert service._later_turn(earlier, request, set())["memory_base"] == stored_memory
    # An agent with nothing stored yet: the conversation's own copy is the start.
    request.memory = None
    assert service._later_turn(earlier, request, set())["memory_base"] == {
        "notes": {"purpose": "Old"},
        "checklist": [],
    }
    # No checkpoint, no base: the turn's copy is then written whole.
    user = await builder_db.user()
    assert await conversations._memory_base(user, uuid4()) is None


@pytest.mark.asyncio
async def test_a_deleted_conversation_admits_no_more_turns(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    row = await conversation(builder_db, user, title="Build an agent")

    async def admit():
        return await db.admit_builder_run(
            **scope(user),
            session_id=row["id"],
            request={"request_id": str(uuid4())},
            require_conversation=True,
        )

    run = await admit()
    with pytest.raises(ValueError, match="Stop the builder"):
        await db.delete_builder_conversation(row["id"], **scope(user))
    await finish_run(builder_db, run)
    assert await db.delete_builder_conversation(row["id"], **scope(user)) is True
    # A message sent from another tab just after the delete is refused.
    with pytest.raises(ValueError, match="was deleted"):
        await admit()


@pytest.mark.asyncio
async def test_a_conversation_with_a_turn_running_is_shown_live_past_its_idle_limit(
    builder_db,  # noqa: F811
    monkeypatch,
):
    user = await builder_db.user()
    agent = await builder_db.agent(user)
    row = await conversation(
        builder_db,
        user,
        agent,
        title="Rewrite the flow",
        transcript=TRANSCRIPT,
        last_activity_at=datetime.now(UTC) - IDLE - timedelta(hours=2),
    )
    live = builder.BuilderSession(id=UUID(row["id"]), checkpoint="in-progress")
    monkeypatch.setattr(builder, "load_session", AsyncMock(return_value=live))
    # Idle and nothing running: what was stored when it ended.
    shown = await builder.conversation_session(user, row)
    assert shown.checkpoint != "in-progress"
    assert [message.content for message in shown.messages] == [
        item["content"] for item in TRANSCRIPT
    ]
    # A turn still running in it: the work in progress.
    run = await start_run(builder_db, user, row)
    opened = await builder.open_workflow_builder(user, agent.id)
    assert opened.id == UUID(row["id"]) and opened.checkpoint == "in-progress"
    assert (
        await execution.session_with_execution(user, UUID(row["id"]))
    ).checkpoint == "in-progress"
    await finish_run(builder_db, run)
