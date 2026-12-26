"""Continue a saved builder session without replacing newer or published work."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage

from api.schemas.workflow_builder import BuilderSession
from api.services.workflow.builder import (
    load_builder_workflow,
    open_workflow_builder,
    save_builder_draft,
)
from api.services.workflow.builder_runtime.working_copy import source_revision
from api.tests.support.builder_db import builder_db  # noqa: F401
from api.tests.support.builder_harness import Conversation, tool_call
from api.utils.workflow_revision import workflow_revision


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workflow_found,conversation",
    [
        (False, {"workflow_id": 41}),  # The agent is in another organisation.
        (True, None),  # The conversation is another user's, or does not exist.
        (True, {"workflow_id": 42}),  # The conversation is about another agent.
        (True, {"workflow_id": None}),  # The conversation never saved an agent.
        (True, {"workflow_id": 41}),
    ],
)
async def test_resume_rejects_another_users_orgs_or_sessions_workflow(
    workflow_found, conversation
):
    session = uuid4()
    user = SimpleNamespace(id=3, selected_organization_id=7)
    workflow = SimpleNamespace(user_id=4)
    allowed = workflow_found and conversation == {"workflow_id": 41}
    with (
        patch(
            "api.services.workflow.builder.db_client.get_workflow",
            AsyncMock(return_value=workflow if workflow_found else None),
        ) as get,
        patch(
            "api.services.workflow.builder.db_client.get_builder_conversation",
            AsyncMock(return_value=conversation),
        ) as get_conversation,
    ):
        if allowed:
            # A teammate's agent can be edited in the caller's own conversation.
            assert await load_builder_workflow(user, session, 41) is workflow
        else:
            with pytest.raises(HTTPException) as error:
                await load_builder_workflow(user, session, 41)
            assert error.value.status_code == 404
    # Both lookups are scoped to the caller, never to ids from the request alone.
    get.assert_awaited_once_with(41, organization_id=7)
    get_conversation.assert_awaited_once_with(
        str(session), organization_id=7, user_id=3
    )


@pytest.mark.asyncio
async def test_save_continued_session_updates_its_existing_draft():
    session = uuid4()
    user = SimpleNamespace(id=3, provider_id="user-3", selected_organization_id=7)
    previous = {"nodes": [], "edges": []}
    state = BuilderSession(
        id=session,
        checkpoint="new",
        workflow_id=41,
        workflow_revision=workflow_revision(previous),
        proposal={
            "name": "Agent",
            "code": "source",
            "summary": "Updated",
            "workflow": previous,
        },
    )
    with (
        patch(
            "api.services.workflow.builder.load_session", AsyncMock(return_value=state)
        ),
        patch(
            "api.services.workflow.builder.load_builder_workflow",
            AsyncMock(return_value=SimpleNamespace(workflow_definition=previous)),
        ),
        patch(
            "api.services.workflow.builder.preview_workflow_code",
            AsyncMock(
                return_value={
                    "valid": True,
                    "name": "Renamed agent",
                    "workflow": previous,
                }
            ),
        ) as preview,
        patch(
            "api.services.workflow.builder.db_client.save_workflow_draft", AsyncMock()
        ) as save,
        patch(
            "api.services.workflow.builder.db_client.create_builder_workflow",
            AsyncMock(),
        ) as create,
        patch(
            "api.services.workflow.builder.db_client.get_workflow_origin",
            AsyncMock(return_value=("blank", True)),
        ),
        patch(
            "api.services.workflow.builder.conversations.note_saved", AsyncMock()
        ) as noted,
    ):
        assert await save_builder_draft(user, session, "new", 41) == 41
        preview.assert_awaited_once_with("source", 7, tidy=False)
        save.assert_awaited_once_with(
            41,
            workflow_definition=previous,
            expected_workflow_revision=state.workflow_revision,
            workflow_name="Renamed agent",
        )
        create.assert_not_called()
        # The conversation remembers what it replaced, so the edit can be undone.
        noted.assert_awaited_once_with(
            user, session, workflow_id=41, before=previous, after=previous
        )
        state.workflow_id = 42
        with pytest.raises(HTTPException) as error:
            await save_builder_draft(user, session, "new", 41)
        assert error.value.status_code == 409
        assert save.await_count == 1 and noted.await_count == 1


@pytest.mark.asyncio
async def test_resume_keeps_history_and_adopts_the_saved_agent_without_showing_its_source():
    def patch_call(code, old, new, call_id):
        return tool_call(
            "patch_workflow",
            {
                "expected_revision": source_revision(code),
                "edits": [{"old_text": old, "new_text": new}],
            },
            call_id,
        )

    conversation = Conversation(
        [
            AIMessage(content="Original conversation"),
            patch_call("latest saved canvas", "latest", "first", "first"),
            AIMessage(content="Changed the greeting."),
            patch_call("first saved canvas", "saved", "edited", "second"),
            AIMessage(content="Changed the ending."),
            patch_call("manually edited canvas", "manually", "finally", "third"),
            AIMessage(content="Kept your edits."),
        ]
    )
    # The conversation began before the agent was saved.
    await conversation.step(message="Build a receptionist")
    context = {"id": 41, "code": "latest saved canvas", "revision": "v1"}
    result = await conversation.step(
        message="Change the greeting", current_workflow=context
    )
    state = await conversation.state()
    assert state["previous_code"] == context["code"] and state["mode"] == "build"
    assert result["workflow_id"] == 41
    assert result["workflow_revision"] == "v1"
    assert [m["content"] for m in result["messages"]][:2] == [
        "Build a receptionist",
        "Original conversation",
    ]
    # The source is context for the model, never part of the visible transcript.
    assert all(context["code"] not in m["content"] for m in result["messages"])
    notice = [m for m in conversation.model.seen[-1] if isinstance(m, HumanMessage)]
    assert context["code"] in notice[-1].content
    assert result["pending"][0]["tool_name"] == "preview_workflow"
    await conversation.validate("first saved canvas")

    # The builder saved that edit itself, so the next request refines it.
    await conversation.step(
        message="Also change the ending",
        current_workflow={**context, "revision": "v2", "unchanged": True},
    )
    assert (await conversation.state())["previous_code"] == "first saved canvas"
    assert context["code"] not in conversation.model.seen[-1][-1].content
    await conversation.validate("first edited canvas")
    # An edit made on the canvas since then wins over the working copy.
    await conversation.step(
        message="Keep my canvas edits",
        current_workflow={
            **context,
            "revision": "v3",
            "code": "manually edited canvas",
            "unchanged": False,
        },
    )
    state = await conversation.state()
    assert state["proposal"] is None
    assert state["previous_code"] == "manually edited canvas"
    assert "manually edited canvas" in conversation.model.seen[-1][-1].content
    final = await conversation.validate("finally edited canvas")
    assert final["proposal"]["code"] == "finally edited canvas"
    assert final["workflow_revision"] == "v3"
    assert final["changes"] == {"edits": 3}


@pytest.mark.asyncio
async def test_builder_updates_preserve_settings_and_release_and_reject_stale_proposals(
    builder_db,  # noqa: F811
):
    db = builder_db.client
    user = await builder_db.user()
    organization_id = user.selected_organization_id
    session = str(uuid4())
    original = {"nodes": [], "edges": []}
    workflow = await db.create_builder_workflow(
        workflow_uuid=str(uuid4()),
        name="Agent",
        workflow_definition=original,
        user_id=user.id,
        organization_id=organization_id,
        builder_session_id=session,
    )
    # The first version records which conversation built the agent. It is kept
    # for origin analytics; conversations are found through their own table.
    assert (
        await db.get_workflow_definition(
            workflow.id, workflow.released_definition_id, organization_id
        )
    ).extra_metadata == {"builder_sessions": {str(user.id): session}}
    assert await db.get_workflow_origin(
        workflow.id, organization_id=organization_id
    ) == ("builder", False)
    await db.save_workflow_draft(
        workflow.id, template_context_variables={"name": "Ada"}
    )
    published = await db.publish_workflow_draft(workflow.id)
    changed = {"nodes": [], "edges": [], "updated": True}
    draft = await db.save_workflow_draft(
        workflow.id,
        workflow_definition=changed,
        expected_workflow_revision=workflow_revision(original),
        workflow_name="Renamed agent",
    )
    assert draft.status == "draft"
    assert draft.version_number == 3
    assert draft.template_context_variables == {"name": "Ada"}
    stored = await db.get_workflow(workflow.id, organization_id=organization_id)
    assert stored.name == "Renamed agent"
    assert stored.released_definition.id == published.id
    assert stored.released_definition.workflow_json == original
    # Retrying an already applied save is safe.
    await db.save_workflow_draft(
        workflow.id,
        workflow_definition=changed,
        expected_workflow_revision=workflow_revision(original),
    )
    with pytest.raises(ValueError, match="workflow changed"):
        await db.save_workflow_draft(
            workflow.id,
            workflow_definition={"nodes": [], "edges": [], "stale": True},
            expected_workflow_revision=workflow_revision(original),
            workflow_name="Stale name",
        )
    assert (await db.get_draft_version(workflow.id)).workflow_json == changed
    stored = await db.get_workflow(workflow.id, organization_id=organization_id)
    assert stored.name == "Renamed agent"


@pytest.mark.asyncio
async def test_open_workflow_without_checkpoint_returns_empty_persistent_session(
    builder_db,  # noqa: F811
):
    user = await builder_db.user()
    workflow = await builder_db.agent(user)
    first = await open_workflow_builder(user, workflow.id)
    second = await open_workflow_builder(user, workflow.id)
    # Refreshes and other tabs share the one conversation before any message.
    assert first.id == second.id
    assert first.messages == [] and first.checkpoint is None
    assert first.workflow_id == workflow.id
    assert first.conversation.status == "open" and not first.conversation.read_only
    # Opening the builder leaves the agent and its versions untouched.
    released = await builder_db.client.get_workflow_definition(
        workflow.id, workflow.released_definition_id, user.selected_organization_id
    )
    assert released.extra_metadata == {}
    assert await builder_db.client.get_draft_version(workflow.id) is None
    # Only a missing checkpoint means an empty session; a failure is not hidden.
    with (
        patch(
            "api.services.workflow.builder.load_session",
            AsyncMock(side_effect=HTTPException(503, "Builder is unavailable")),
        ),
        pytest.raises(HTTPException) as unavailable,
    ):
        await open_workflow_builder(user, workflow.id)
    assert unavailable.value.status_code == 503
    outsider = await builder_db.user()
    with pytest.raises(HTTPException) as error:
        await open_workflow_builder(outsider, workflow.id)
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        await open_workflow_builder(
            SimpleNamespace(id=user.id, selected_organization_id=None), workflow.id
        )
    assert error.value.status_code == 403
