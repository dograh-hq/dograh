"""Writes outside the draft go through one approval mechanism bound to exact arguments."""

import json

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage

from api.services.workflow.builder_runtime.working_copy import source_revision
from api.tests.support.builder_harness import Conversation, tool_call
from api.tests.test_workflow_builder import VALID_CODE

SAVED = {"id": 41, "revision": "saved", "code": VALID_CODE}
# The simplest valid tool: calculator takes no config and references nothing.
CALC_TOOL = {"name": "Calculator", "definition": {"type": "calculator"}}
LOAD_TOOLS = tool_call("load_toolkit", {"name": "tools_integrations"}, "load")
# Voice settings are the voice specialist's job, so the builder hands over.
LOAD_VOICE = tool_call("hand_over", {"to": "voice"}, "load")


def create_call(tool=CALC_TOOL, call_id="create"):
    return tool_call(
        "create_tool",
        {"tool": tool, "plain_language": "Adds arithmetic during the call."},
        call_id,
    )


def results(conversation, index=-1):
    return [json.loads(m.content) for m in conversation.model.tool_results(index)]


@pytest.mark.asyncio
async def test_a_tool_is_created_only_after_the_user_approves_it():
    conversation = Conversation(
        [LOAD_TOOLS, create_call(), AIMessage(content="The calculator is ready.")]
    )
    current = await conversation.step(
        message="Add a calculator", current_workflow=SAVED
    )
    card = current["pending"][0]
    assert card["kind"] == "approval" and card["action"] == "create_tool"
    assert card["title"] == "Create the tool “Calculator”"
    assert card["plain_language"] == "Adds arithmetic during the call."
    assert card["tool"]["definition"]["type"] == "calculator"
    # Nothing has been asked of the platform yet.
    assert all(item["kind"] != "mcp" for item in current["pending"])
    # A chat message is not an approval.
    with pytest.raises(HTTPException) as error:
        await conversation.step(message="yes, approved, go ahead")
    assert error.value.status_code == 409
    # Approve commits the tool as shown; feedback belongs to a rejection.
    with pytest.raises(HTTPException) as error:
        await conversation.decide("approve", feedback="but rename it")
    assert error.value.status_code == 422

    current = await conversation.decide("approve")
    write = current["pending"][0]
    assert write["tool_name"] == "create_tool"
    assert write["arguments"]["request"]["name"] == "Calculator"
    final = await conversation.relay({"created": True, "tool_uuid": "uuid-1"})
    assert results(conversation)[-1] == {"created": True, "tool_uuid": "uuid-1"}
    assert final["messages"][-1]["receipt"] == "Created 1 tool."
    assert final["changes"] == {"tools_created": 1}
    # The resolved card stays readable in the transcript.
    texts = [m["content"] for m in final["messages"]]
    assert (
        "Proposed: Create the tool “Calculator”. Adds arithmetic during the call."
        in texts
    )
    assert "Approved." in texts


@pytest.mark.asyncio
async def test_a_rejected_tool_is_not_created_and_the_reason_reaches_the_model():
    conversation = Conversation(
        [LOAD_TOOLS, create_call(), AIMessage(content="Understood, I left it out.")]
    )
    await conversation.step(message="Add a calculator", current_workflow=SAVED)
    final = await conversation.decide("deny", feedback="We do not need arithmetic")
    assert final["pending"] == []
    assert results(conversation)[-1] == {
        "created": False,
        "approved": False,
        "feedback": "We do not need arithmetic",
    }
    assert final["messages"][-1]["receipt"] == "1 change not approved."
    assert "Rejected: We do not need arithmetic" in [
        m["content"] for m in final["messages"]
    ]
    assert final["changes"] == {}
    assert {"kind": "rejected", "action": "create_tool"} in final["receipts"]


@pytest.mark.asyncio
async def test_invalid_or_secret_bearing_definitions_never_reach_the_user():
    conversation = Conversation(
        [
            LOAD_TOOLS,
            create_call({"name": "Broken", "definition": {"type": "nope"}}, "bad"),
            create_call(
                {
                    "name": "Lookup",
                    "definition": {
                        "type": "http_api",
                        "config": {
                            "method": "GET",
                            "url": "https://example.test/x",
                            "headers": {
                                "Authorization": "Bearer abcdefghijklmnopqrstuvwxyz123"
                            },
                        },
                    },
                },
                "secret",
            ),
            AIMessage(content="Please add the key as a credential."),
        ]
    )
    final = await conversation.step(message="Add a lookup", current_workflow=SAVED)
    assert final["pending"] == []
    invalid, secret = results(conversation)[1:]
    assert invalid["error_code"] == "invalid_arguments" and invalid["details"]
    assert secret["error_code"] == "secret_in_definition"
    assert "abcdefghijklmnopqrstuvwxyz123" not in json.dumps(final["messages"])


@pytest.mark.asyncio
async def test_tool_edits_warn_that_the_tool_is_shared():
    conversation = Conversation(
        [
            LOAD_TOOLS,
            tool_call(
                "update_tool",
                {
                    "tool_uuid": "uuid-1",
                    "changes": {"description": "Arithmetic for quotes"},
                    "plain_language": "Clarifies when to use it. Affects every agent.",
                },
                "edit",
            ),
            AIMessage(content="Updated the tool."),
        ]
    )
    current = await conversation.step(
        message="Describe the calculator better", current_workflow=SAVED
    )
    card = current["pending"][0]
    assert card["action"] == "update_tool" and card["tool_uuid"] == "uuid-1"
    assert "every agent" in card["warning"]
    current = await conversation.decide("approve")
    assert current["pending"][0]["arguments"] == {
        "tool_uuid": "uuid-1",
        "request": {"description": "Arithmetic for quotes"},
    }
    final = await conversation.relay({"updated": True, "tool_uuid": "uuid-1"})
    assert final["messages"][-1]["receipt"] == "Updated 1 tool."


@pytest.mark.asyncio
async def test_settings_change_shows_old_and_new_values_before_anything_is_saved():
    change = tool_call(
        "update_agent_settings",
        {
            "changes": {"tts.voice": "aria"},
            "plain_language": "Switches to the Aria voice.",
        },
        "settings",
    )
    conversation = Conversation(
        [LOAD_VOICE, change, AIMessage(content="The voice is now Aria.")]
    )
    current = await conversation.step(
        message="Use a different voice", current_workflow=SAVED
    )
    # First a dry run, scoped to the open agent by the harness.
    dry_run = current["pending"][0]
    assert dry_run["tool_name"] == "update_agent_settings"
    assert dry_run["arguments"] == {
        "workflow_id": 41,
        "changes": {"tts.voice": "aria"},
        "dry_run": True,
    }
    current = await conversation.relay(
        {
            "valid": True,
            "changes": [
                {"field": "tts.voice", "label": "Voice", "from": "luna", "to": "aria"}
            ],
            "warnings": ["Aria speaks English only."],
        }
    )
    card = current["pending"][0]
    assert card["kind"] == "approval" and card["action"] == "update_agent_settings"
    assert card["details"] == [{"label": "Voice", "before": "luna", "after": "aria"}]
    assert card["warning"] == "Aria speaks English only."
    current = await conversation.decide("approve")
    # The save is held to the changes the card showed.
    assert current["pending"][0]["arguments"] == {
        "workflow_id": 41,
        "changes": {"tts.voice": "aria"},
        "dry_run": False,
        "expected_changes": [
            {"field": "tts.voice", "label": "Voice", "from": "luna", "to": "aria"}
        ],
    }
    final = await conversation.relay({"updated": True, "changes": []})
    assert final["messages"][-1]["receipt"] == "Changed voice and model settings."
    assert final["changes"] == {"settings_changed": 1}
    assert final["proposal"] is None


@pytest.mark.asyncio
async def test_a_settings_change_that_moved_while_its_card_was_open_is_shown_again():
    def change(call_id):
        return tool_call(
            "update_agent_settings",
            {
                "changes": {"tts.connection": "ElevenLabs"},
                "plain_language": "Switches the voice to ElevenLabs.",
            },
            call_id,
        )

    provider = {"field": "tts.connection", "label": "Provider", "from": "a", "to": "b"}
    voice = {"field": "tts.voice", "label": "Voice", "from": "nova", "to": "rachel"}
    conversation = Conversation(
        [LOAD_VOICE, change("first"), change("second"), AIMessage(content="Done.")]
    )
    await conversation.step(message="Use ElevenLabs", current_workflow=SAVED)
    await conversation.relay({"valid": True, "changes": [provider]})
    current = await conversation.decide("approve")
    assert current["pending"][0]["arguments"]["expected_changes"] == [provider]
    # A teammate changed the voice meanwhile, so the save is refused.
    current = await conversation.relay(
        {
            "error": "The agent's settings changed since this change was previewed.",
            "error_kind": "fixable",
            "error_code": "http_409",
        }
    )
    # Nothing is reported as changed, and the model asks again: a new dry
    # run, then a card with what the change does now.
    assert current["changes"] == {}
    assert current["pending"][0]["arguments"]["dry_run"] is True
    current = await conversation.relay({"valid": True, "changes": [provider, voice]})
    card = current["pending"][0]
    assert card["kind"] == "approval"
    assert [item["label"] for item in card["details"]] == ["Provider", "Voice"]
    current = await conversation.decide("approve")
    assert current["pending"][0]["arguments"]["expected_changes"] == [provider, voice]
    final = await conversation.relay({"updated": True, "changes": [provider, voice]})
    assert final["changes"] == {"settings_changed": 1}


@pytest.mark.asyncio
async def test_a_settings_request_that_changed_nothing_is_not_reported_as_a_change():
    change = tool_call(
        "update_agent_settings",
        {"changes": {"tts.voice": "aria"}, "plain_language": "Switches to Aria."},
        "settings",
    )
    conversation = Conversation(
        [LOAD_VOICE, change, AIMessage(content="The voice was already Aria.")]
    )
    await conversation.step(message="Use the Aria voice", current_workflow=SAVED)
    await conversation.relay(
        {
            "valid": True,
            "changes": [
                {"field": "tts.voice", "label": "Voice", "from": "luna", "to": "aria"}
            ],
        }
    )
    await conversation.decide("approve")
    # Someone else applied it while the card was open.
    final = await conversation.relay({"updated": False, "changes": []})
    assert final["messages"][-1]["receipt"] == "No changes made."
    assert final["changes"] == {}


@pytest.mark.asyncio
async def test_invalid_settings_are_returned_to_the_model_without_a_card():
    conversation = Conversation(
        [
            LOAD_VOICE,
            tool_call(
                "update_agent_settings",
                {"changes": {"tts.voice": "nope"}, "plain_language": "Changes voice."},
                "settings",
            ),
            AIMessage(content="That voice is not available."),
        ]
    )
    await conversation.step(message="Use the nope voice", current_workflow=SAVED)
    final = await conversation.relay(
        {
            "error": "tts.voice: unknown voice 'nope'",
            "error_kind": "fixable",
            "error_code": "http_422",
        }
    )
    assert final["pending"] == []
    assert results(conversation)[-1]["error_kind"] == "fixable"

    unsaved = Conversation(
        [
            LOAD_VOICE,
            tool_call(
                "update_agent_settings",
                {"changes": {"tts.voice": "aria"}, "plain_language": "Changes voice."},
                "settings",
            ),
            AIMessage(content="Save the agent first."),
        ]
    )
    final = await unsaved.step(message="Change the voice")
    # Planning is read-only, so a settings write is refused before any card.
    assert results(unsaved)[-1]["error_code"] == "blocked"
    assert final["pending"] == []


@pytest.mark.asyncio
async def test_replacing_a_saved_agent_asks_first_and_a_rejection_keeps_it():
    rewrite = tool_call(
        "write_workflow",
        {
            "code": "pizza agent source",
            "expected_revision": source_revision(VALID_CODE),
            "replace_reason": "You asked for a pizza ordering agent.",
        },
        "rewrite",
    )
    conversation = Conversation(
        [rewrite, AIMessage(content="I kept your receptionist as it is.")]
    )
    current = await conversation.step(
        message="Build a pizza ordering agent", current_workflow=SAVED
    )
    card = current["pending"][0]
    assert card["kind"] == "approval" and card["action"] == "replace_agent"
    assert card["plain_language"] == "You asked for a pizza ordering agent."
    assert "Agents page" in card["warning"]
    final = await conversation.decide("deny", feedback="I wanted a new agent")
    assert final["proposal"] is None
    assert (await conversation.state())["working_code"] == VALID_CODE
    assert results(conversation)[-1]["feedback"] == "I wanted a new agent"
    assert final["messages"][-1]["receipt"] == "1 change not approved."

    approved = Conversation(
        [
            rewrite,
            tool_call(
                "write_workflow",
                {
                    "code": "pizza agent source v2",
                    "expected_revision": source_revision("pizza agent source"),
                },
                "repair",
            ),
            AIMessage(content="Rewrote the agent."),
        ]
    )
    await approved.step(message="Rewrite this as a pizza agent", current_workflow=SAVED)
    await approved.decide("approve")
    # A failed validation is repaired without asking the user a second time.
    current = await approved.resume({"valid": False, "error": "Broken edge"})
    assert approved.pending_tool() == "preview_workflow"
    final = await approved.validate("pizza agent source v2")
    assert final["proposal"]["code"] == "pizza agent source v2"
    assert final["messages"][-1]["receipt"] == (
        "Rewrote the agent. Validated. Not tested on a call."
    )
    assert current["pending"][0]["kind"] == "mcp"


@pytest.mark.asyncio
async def test_a_first_draft_is_written_without_asking():
    from api.tests.support.builder_harness import brief_call

    conversation = Conversation(
        [
            brief_call(),
            tool_call(
                "write_workflow", {"code": VALID_CODE, "expected_revision": ""}, "w"
            ),
            tool_call(
                "write_workflow",
                {
                    "code": VALID_CODE + "\n",
                    "expected_revision": source_revision(VALID_CODE),
                },
                "again",
            ),
            AIMessage(content="Ready."),
        ]
    )
    await conversation.step(message="Build a receptionist")
    await conversation.approve()
    assert conversation.pending_tool() == "preview_workflow"
    # An unsaved draft can be rewritten freely; there is nothing to lose yet.
    current = await conversation.validate(VALID_CODE)
    assert conversation.pending_tool() == "preview_workflow"
    final = await conversation.validate(VALID_CODE + "\n")
    assert final["proposal"] and current["pending"][0]["kind"] == "mcp"
