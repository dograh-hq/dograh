"""Request-independent execution, replay, cancellation and tenant boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from api.enums import PostHogEvent
from api.schemas.workflow_builder import BuilderSession, BuilderTurnRequest
from api.services.workflow import builder
from api.services.workflow.builder_runtime import execution
from api.tests.support.builder_execution import (
    builder_execution as _builder_execution,  # noqa: F401
)

USER = SimpleNamespace(id=3, provider_id="user-3", selected_organization_id=7)


@pytest.mark.asyncio
@pytest.mark.parametrize("raised", [False, True])
async def test_failed_turn_sends_latest_checkpoint_before_error(
    builder_execution, monkeypatch, raised
):
    session_id = uuid4()
    latest = BuilderSession(
        id=session_id, checkpoint="after-failed-inference", can_continue=True
    )
    monkeypatch.setattr(builder, "load_session", AsyncMock(return_value=latest))

    async def turn(*args):
        if raised:
            raise RuntimeError("private failure")
        yield {"type": "error", "message": "Try again"}

    monkeypatch.setattr(builder, "builder_turn", turn)
    run = await execution.admit_builder_turn(
        USER,
        session_id,
        BuilderTurnRequest(request_id=uuid4(), message="Build an agent"),
    )
    await asyncio.wait_for(asyncio.gather(*builder_execution.tasks), timeout=5)
    events = [row["event"] for row in builder_execution.events[run["id"]]]
    assert events[-2]["type"] == "session"
    assert events[-2]["session"]["checkpoint"] == "after-failed-inference"
    assert events[-2]["session"]["can_continue"]
    assert events[-1]["type"] == "error"
    assert run["status"] == "failed"


@pytest.mark.asyncio
async def test_disconnect_does_not_cancel_worker_or_prevent_existing_draft_save(
    builder_execution, monkeypatch
):
    session_id = uuid4()
    release = asyncio.Event()
    finished = BuilderSession(
        id=session_id,
        checkpoint="final",
        workflow_id=41,
        proposal={
            "name": "Agent",
            "code": "source",
            "summary": "Updated",
            "workflow": {},
        },
    )

    async def turn(*args):
        await release.wait()
        yield {"type": "session", "session": finished.model_dump(mode="json")}
        yield {"type": "done"}

    monkeypatch.setattr(builder, "load_builder_workflow", AsyncMock())
    monkeypatch.setattr(builder, "builder_turn", turn)
    save = AsyncMock(return_value=41)
    monkeypatch.setattr(builder, "save_builder_draft", save)
    request = BuilderTurnRequest(
        request_id=uuid4(), message="Change greeting", workflow_id=41
    )
    # An agent's conversation is created by opening the builder on it.
    with pytest.raises(HTTPException) as unopened:
        await execution.admit_builder_turn(USER, session_id, request)
    assert unopened.value.status_code == 404
    assert not builder_execution.rows
    await builder_execution.open_conversation(USER, session_id, workflow_id=41)
    run = await execution.admit_builder_turn(USER, session_id, request)
    stream = execution.stream_builder_run(USER, session_id, run["id"])
    assert '"type": "run"' in await anext(stream)
    await stream.aclose()
    release.set()
    await asyncio.gather(*builder_execution.tasks)
    assert run["status"] == "completed"
    save.assert_awaited_once()
    events = builder_execution.events[run["id"]]
    assert [e["event"]["type"] for e in events][-2:] == ["session", "done"]
    saved = next(e for e in events if e["event"]["type"] == "saved")
    replay = [
        event
        async for event in execution.stream_builder_run(
            USER, session_id, run["id"], after=saved["seq"] - 1
        )
    ]
    assert '"type": "saved"' in replay[1]
    await execution.admit_builder_turn(USER, session_id, request)
    assert len(builder_execution.tasks) == 1


@pytest.mark.asyncio
async def test_restarted_worker_continues_checkpoint_without_repeating_message(
    builder_execution, monkeypatch
):
    session_id, request_id = uuid4(), uuid4()
    request = BuilderTurnRequest(
        request_id=request_id, message="Edit greeting", checkpoint="old"
    )
    # Persist admission but simulate the first worker exiting after checkpointing.
    run = await execution.db_client.admit_builder_run(
        **execution._scope(USER, session_id), request=request.model_dump(mode="json")
    )
    run.update(attempts=1, status="running")
    current = BuilderSession(
        id=session_id,
        checkpoint="advanced",
        can_continue=True,
        pending=[
            {
                "id": "preview",
                "kind": "mcp",
                "tool_name": "preview_workflow",
                "arguments": {"code": "source"},
            }
        ],
    )
    monkeypatch.setattr(builder, "load_session", AsyncMock(return_value=current))
    seen = []

    async def turn(actor, id, resumed):
        seen.append(resumed)
        yield {
            "type": "session",
            "session": BuilderSession(id=id, checkpoint="done").model_dump(mode="json"),
        }
        yield {"type": "done"}

    monkeypatch.setattr(builder, "builder_turn", turn)
    await execution.execute_builder_run(str(request_id))
    assert seen[0].message is None
    assert seen[0].checkpoint == "advanced"
    assert run["status"] == "completed"


@pytest.mark.asyncio
async def test_stop_cancels_worker_and_returns_preserved_session(
    builder_execution, monkeypatch
):
    session_id = uuid4()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def turn(*args):
        started.set()
        try:
            await asyncio.Event().wait()
            yield {}
        finally:
            cancelled.set()

    monkeypatch.setattr(builder, "builder_turn", turn)
    monkeypatch.setattr(
        builder,
        "load_session",
        AsyncMock(
            return_value=BuilderSession(
                id=session_id, checkpoint="working", can_continue=True
            )
        ),
    )
    run = await execution.admit_builder_turn(
        USER, session_id, BuilderTurnRequest(request_id=uuid4(), message="Edit")
    )
    await started.wait()
    assert await execution.cancel_run(USER, session_id, UUID(run["id"])) == {
        "cancel_requested": True
    }
    await asyncio.wait_for(asyncio.gather(*builder_execution.tasks), timeout=3)
    assert cancelled.is_set()
    assert run["status"] == "cancelled"
    events = builder_execution.events[run["id"]]
    assert events[-2]["event"]["session"]["checkpoint"] == "working"
    assert events[-1]["event"]["type"] == "cancelled"


@pytest.mark.asyncio
async def test_run_events_and_stop_are_scoped_to_org_user_and_session(
    builder_execution, monkeypatch
):
    monkeypatch.setattr(execution, "enqueue_builder_run", AsyncMock())
    id = uuid4()
    run = await execution.admit_builder_turn(
        USER, id, BuilderTurnRequest(request_id=uuid4(), message="Build")
    )
    for actor, session in [
        (SimpleNamespace(id=4, selected_organization_id=7), id),
        (SimpleNamespace(id=3, selected_organization_id=8), id),
        (USER, uuid4()),
    ]:
        with pytest.raises(HTTPException) as error:
            await execution.cancel_run(actor, session, UUID(run["id"]))
        assert error.value.status_code == 404
    assert not run["cancel_requested"]


@pytest.mark.asyncio
async def test_revoked_membership_prevents_background_mutation(
    builder_execution, monkeypatch
):
    monkeypatch.setattr(
        execution.db_client,
        "is_user_member_of_organization",
        AsyncMock(return_value=False),
    )
    turn = AsyncMock()
    monkeypatch.setattr(builder, "builder_turn", turn)
    run = await execution.admit_builder_turn(
        USER, uuid4(), BuilderTurnRequest(request_id=uuid4(), message="Build")
    )
    await asyncio.gather(*builder_execution.tasks)
    assert run["status"] == "failed"
    turn.assert_not_called()


@pytest.mark.asyncio
async def test_queued_run_reports_waiting_without_a_worker(
    builder_execution, monkeypatch
):
    import json

    monkeypatch.setattr(execution, "enqueue_builder_run", AsyncMock())
    monkeypatch.setattr(execution.asyncio, "sleep", AsyncMock())
    session_id = uuid4()
    run = await execution.admit_builder_turn(
        USER, session_id, BuilderTurnRequest(request_id=uuid4(), message="Build")
    )
    stream = execution.stream_builder_run(USER, session_id, run["id"])
    try:
        assert json.loads((await anext(stream))[6:])["type"] == "run"
        queued = json.loads((await anext(stream))[6:])
        assert queued["type"] == "status"
        assert "queued" in queued["message"]
        waiting = json.loads((await anext(stream))[6:])
        assert "still waiting" in waiting["message"]
        assert "Thinking" not in waiting["message"]
        assert run["attempts"] == 0
        run["status"] = "running"
        await execution.db_client.append_builder_event(
            run["id"], {"type": "status", "message": "Thinking about your agent…"}
        )
        assert "Thinking about your agent" in await anext(stream)
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_first_message_creates_and_titles_the_conversation_once(
    builder_execution, monkeypatch
):
    monkeypatch.setattr(execution, "enqueue_builder_run", AsyncMock())
    session_id = uuid4()
    request = BuilderTurnRequest(
        request_id=uuid4(), message="Build a receptionist for a dental clinic"
    )
    run = await execution.admit_builder_turn(USER, session_id, request)
    row = builder_execution.conversations[str(session_id)]
    assert (row["organization_id"], row["user_id"]) == (7, 3)
    assert row["title"] == "Build a receptionist for a dental clinic"
    assert row["workflow_id"] is None and row["status"] == "open"
    started = [
        call.kwargs
        for call in builder_execution.analytics.await_args_list
        if call.kwargs["event"] == PostHogEvent.BUILDER_CONVERSATION_STARTED
    ]
    assert [item["properties"]["session_id"] for item in started] == [str(session_id)]
    # A retried admission returns the same run and is not counted again.
    assert await execution.admit_builder_turn(USER, session_id, request) == run
    run["status"] = "completed"
    await execution.admit_builder_turn(
        USER, session_id, BuilderTurnRequest(request_id=uuid4(), message="Shorter")
    )
    assert row["title"] == "Build a receptionist for a dental clinic"
    assert builder_execution.analytics.await_count == len(started)


@pytest.mark.asyncio
async def test_ended_conversation_refuses_new_turns_but_replays_an_admitted_one(
    builder_execution, monkeypatch
):
    monkeypatch.setattr(execution, "enqueue_builder_run", AsyncMock())
    session_id = uuid4()
    request = BuilderTurnRequest(request_id=uuid4(), message="Build an agent")
    run = await execution.admit_builder_turn(USER, session_id, request)
    run["status"] = "completed"
    builder_execution.conversations[str(session_id)]["status"] = "closed"
    with pytest.raises(HTTPException) as ended:
        await execution.admit_builder_turn(
            USER, session_id, BuilderTurnRequest(request_id=uuid4(), message="More")
        )
    assert ended.value.status_code == 409
    assert "Start a new conversation" in ended.value.detail
    assert len(builder_execution.rows) == 1
    # The request that was already admitted is still answered with its run.
    assert await execution.admit_builder_turn(USER, session_id, request) == run


@pytest.mark.asyncio
async def test_session_requires_a_conversation_and_reports_its_run(
    builder_execution, monkeypatch
):
    monkeypatch.setattr(execution, "enqueue_builder_run", AsyncMock())
    session_id = uuid4()
    with pytest.raises(HTTPException) as missing:
        await execution.session_with_execution(USER, session_id)
    assert missing.value.status_code == 404
    run = await execution.admit_builder_turn(
        USER, session_id, BuilderTurnRequest(request_id=uuid4(), message="Build")
    )
    loaded = BuilderSession(id=session_id, checkpoint="current")
    monkeypatch.setattr(builder, "load_session", AsyncMock(return_value=loaded))
    session = await execution.session_with_execution(USER, session_id)
    assert session.active_run_id == UUID(run["id"]) and session.run_status == "queued"
    assert session.conversation.title == "Build"
    assert session.conversation.read_only is False
    # Another organisation or user never sees it, even with the session id.
    for actor in (
        SimpleNamespace(id=3, selected_organization_id=8),
        SimpleNamespace(id=4, selected_organization_id=7),
    ):
        with pytest.raises(HTTPException) as hidden:
            await execution.session_with_execution(actor, session_id)
        assert hidden.value.status_code == 404
    run["status"] = "completed"
    session = await execution.session_with_execution(USER, session_id)
    assert session.active_run_id is None and session.run_status == "completed"


@pytest.mark.asyncio
async def test_finished_turn_stores_the_transcript_and_reports_what_it_could_not_do(
    builder_execution, monkeypatch
):
    session_id = uuid4()
    finished = BuilderSession(
        id=session_id,
        checkpoint="final",
        messages=[
            {"id": "1", "role": "user", "content": "Send an SMS after the call"},
            {
                "id": "2",
                "role": "assistant",
                "content": "Dograh cannot send SMS.",
                "receipt": "No changes made.",
            },
        ],
        receipts=[
            {"kind": "pack_loaded", "pack": "telephony", "implicit": True},
            {"kind": "unsupported_request", "category": "integrations"},
            {"kind": "rejected", "action": "create_tool"},
        ],
    )

    async def turn(*args):
        yield {"type": "session", "session": finished.model_dump(mode="json")}
        yield {"type": "done"}

    monkeypatch.setattr(builder, "builder_turn", turn)
    run = await execution.admit_builder_turn(
        USER,
        session_id,
        BuilderTurnRequest(request_id=uuid4(), message="Send an SMS after the call"),
    )
    await asyncio.wait_for(asyncio.gather(*builder_execution.tasks), timeout=5)
    assert run["status"] == "completed"
    row = builder_execution.conversations[str(session_id)]
    assert [item["content"] for item in row["transcript"]] == [
        "Send an SMS after the call",
        "Dograh cannot send SMS.",
    ]
    assert row["summary"].startswith("First request: Send an SMS after the call")
    # The session the browser receives names its conversation.
    sent = builder_execution.events[run["id"]][-2]["event"]["session"]
    assert sent["conversation"]["title"] == "Send an SMS after the call"
    reported = {
        call.kwargs["event"]: call.kwargs["properties"]
        for call in builder_execution.analytics.await_args_list
    }
    assert reported[PostHogEvent.BUILDER_UNSUPPORTED_REQUEST]["category"] == (
        "integrations"
    )
    assert reported[PostHogEvent.BUILDER_APPROVAL_REJECTED]["action"] == "create_tool"
    assert reported[PostHogEvent.BUILDER_PACK_LOADED] == {
        "session_id": str(session_id),
        "pack": "telephony",
        "implicit": True,
    }
    # Nothing was built, so no agent is reported.
    assert PostHogEvent.BUILDER_AGENT_BUILT not in reported


@pytest.mark.asyncio
async def test_a_message_refused_while_another_runs_leaves_the_conversation_alone(
    builder_execution, monkeypatch
):
    monkeypatch.setattr(execution, "enqueue_builder_run", AsyncMock())
    session_id = uuid4()
    await execution.admit_builder_turn(
        USER, session_id, BuilderTurnRequest(request_id=uuid4(), message="Build it")
    )
    row = builder_execution.conversations[str(session_id)]
    row["title"] = ""
    touched = row["last_activity_at"]
    counted = builder_execution.analytics.await_count
    with pytest.raises(HTTPException) as busy:
        await execution.admit_builder_turn(
            USER,
            session_id,
            BuilderTurnRequest(request_id=uuid4(), message="And a goodbye"),
        )
    assert busy.value.status_code == 409
    # Not titled, not counted as started, and its idle timer did not move.
    assert row["title"] == "" and row["last_activity_at"] == touched
    assert builder_execution.analytics.await_count == counted


@pytest.mark.asyncio
async def test_a_turn_stopped_before_its_first_checkpoint_still_shows_the_request(
    builder_execution, monkeypatch
):
    session_id = uuid4()
    started = asyncio.Event()

    async def turn(*args):
        started.set()
        await asyncio.Event().wait()
        yield {}

    monkeypatch.setattr(builder, "builder_turn", turn)
    monkeypatch.setattr(
        builder,
        "load_session",
        AsyncMock(side_effect=HTTPException(404, "Builder session not found")),
    )
    request = BuilderTurnRequest(request_id=uuid4(), message="Build a receptionist")
    run = await execution.admit_builder_turn(USER, session_id, request)
    await started.wait()
    await execution.cancel_run(USER, session_id, UUID(run["id"]))
    await asyncio.wait_for(asyncio.gather(*builder_execution.tasks), timeout=3)
    assert run["status"] == "cancelled"
    # History is titled by this request, so it has to show it.
    assert builder_execution.conversations[str(session_id)]["transcript"] == [
        {
            "id": str(request.request_id),
            "role": "user",
            "content": "Build a receptionist",
        }
    ]
