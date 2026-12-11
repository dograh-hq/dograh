import asyncio
import json
from uuid import UUID

from fastapi import HTTPException
from langchain_core.messages import HumanMessage
from langgraph.types import Command

from api.db import db_client

from .agent import build_agent, holder
from .model import BUILDER_USAGE_CONTEXT, BuilderChatModel
from .prompt import (
    opening_message,
    render_checklist,
    render_notes,
    turn_message,
)
from .registry import ASSISTANT, BUILDER, HARNESS_VERSION, starting_holder
from .schemas import (
    BuilderStep,
    validate_answers,
    validate_plan_decision,
    validate_tool_decision,
)

CHECKLIST_LINKS = {
    "tool": "/tools",
    "credential": "/credentials",
    "knowledge": "/files",
    "telephony": "/telephony-configurations",
    "voice_model": "/model-configurations",
}


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def display_messages(messages: list, *, pending_brief: bool = False) -> list[dict]:
    """The transcript as the user saw it, including answered and resolved cards.

    Works on the public channel of any harness version, so it also builds the
    display transcript of conversations that started before conversations were
    stored.
    """
    shown: list[dict] = []
    question_calls: dict[str, list] = {}
    briefs: list[dict] = []
    for message in messages:
        for call in getattr(message, "tool_calls", None) or []:
            if call["name"] == "ask_questions":
                question_calls[call["id"]] = call["args"].get("questions", [])
        if (
            message.type == "tool"
            and getattr(message, "tool_call_id", None) in question_calls
        ):
            try:
                answers = json.loads(message.content)
                if answers.get("skipped"):
                    content = "Skipped the questions."
                else:
                    content = "\n".join(
                        f"{question['title']}: {', '.join(answers[question['id']])}"
                        for question in question_calls[message.tool_call_id]
                    )
                shown.append({"id": message.id, "role": "user", "content": content})
            except (ValueError, TypeError, KeyError, AttributeError):
                pass  # A tool error is for the agent to recover from, not a user answer.
        if message.type in ("human", "ai"):
            content = _text(message.content)
            if content.strip():
                entry = {
                    "id": message.id or str(len(shown)),
                    "role": "user" if message.type == "human" else "assistant",
                    "content": content,
                }
                receipt = getattr(message, "additional_kwargs", {}).get("receipt")
                if receipt:
                    entry["receipt"] = receipt
                shown.append(entry)
        for call in getattr(message, "tool_calls", None) or []:
            if call["name"] == "submit_brief" and isinstance(
                call["args"].get("brief"), dict
            ):
                card = {
                    "id": f"{message.id or len(shown)}:{call['id']}",
                    "role": "assistant",
                    "content": "",
                    "card": {"kind": "brief", "brief": call["args"]["brief"]},
                }
                briefs.append(card)
                shown.append(card)
    if pending_brief and briefs:
        # The newest brief is still on screen as an approval card.
        shown.remove(briefs[-1])
    return shown


def present_checklist(checklist: list[dict] | None) -> list[dict]:
    return [
        {**item, "href": CHECKLIST_LINKS.get(item.get("kind", "other"))}
        for item in checklist or []
    ]


def present(snapshot, session_id) -> dict:
    values = snapshot.values
    pending = [
        {"id": item.id, **item.value}
        for task in snapshot.tasks
        for item in task.interrupts
    ]
    return {
        "id": str(session_id),
        "workflow_id": values.get("workflow_id"),
        "workflow_revision": values.get("workflow_revision"),
        "checkpoint": (snapshot.config or {})
        .get("configurable", {})
        .get("checkpoint_id"),
        "messages": display_messages(
            values.get("messages", []),
            pending_brief=any(item["kind"] == "plan_approval" for item in pending),
        ),
        "pending": pending,
        "proposal": values.get("proposal"),
        "can_continue": bool(snapshot.next),
        "model": BUILDER_USAGE_CONTEXT,
        # Who has the conversation, and what may be written: assist for anyone
        # but the builder, plan and build for the builder before and after
        # there is an agent to write to.
        "holder": holder(values) if values else None,
        "mode": values.get("mode"),
        "loaded_packs": values.get("loaded_packs") or [],
        "notes": values.get("notes") or {},
        "checklist": present_checklist(values.get("checklist")),
        "changes": values.get("changes") or {},
        "receipts": values.get("receipts") or [],
        "harness_version": values.get("harness_version"),
    }


def _first_turn(session_id, request: BuilderStep, mcp_names: set[str]) -> dict:
    workflow = request.current_workflow
    code = workflow["code"] if workflow else request.carried_code
    # A draft carried over from an unsaved conversation has not been checked
    # here yet: it counts as a change until it validates, so it is offered
    # for testing again.
    carried = workflow is None and bool(request.carried_code)
    memory = request.memory or {}
    # Every conversation starts with the assistant, which reads the request
    # and hands it to whoever does that job. Where the user is plays no part.
    # A starting choice is the user saying what they want, so its specialist
    # has the conversation from the first call.
    # A draft carried over from an unsaved conversation is the builder's
    # unfinished work: it has to be checked again before anything else.
    who = BUILDER if carried else starting_holder(request.capability, mcp_names)
    mode = ("build" if code else "plan") if who == BUILDER else "assist"
    return {
        "harness_version": HARNESS_VERSION,
        "conversation_id": str(session_id),
        "holder": who,
        "mode": mode,
        "workflow_id": workflow["id"] if workflow else None,
        "workflow_revision": workflow["revision"] if workflow else None,
        "previous_code": "" if carried else code,
        "working_code": code,
        "edit_history": [],
        "loaded_packs": [],
        "notes": memory.get("notes") or {},
        "checklist": memory.get("checklist") or [],
        "memory_base": {
            "notes": memory.get("notes") or {},
            "checklist": memory.get("checklist") or [],
        },
        "changes": {},
        "question_cards": 0,
        "history_cut": 0,
        "proposal": None,
        "validated_working_copy": None,
        "agent_messages": [
            HumanMessage(
                content=opening_message(
                    request=request.message,
                    notes=memory.get("notes"),
                    checklist=memory.get("checklist"),
                    code=code,
                    previous_summary=request.previous_summary,
                    carried=carried,
                )
            )
        ],
    }


def _later_turn(values: dict, request: BuilderStep, mcp_names: set[str]) -> dict:
    """Append this request and only what changed since the model last looked."""
    workflow = request.current_workflow
    code = (
        values.get("working_code")
        or (values.get("proposal") or {}).get("code")
        or values.get("previous_code")
    )
    update: dict = {}
    changed_code = None
    if workflow is not None:
        update.update(
            workflow_id=workflow["id"], workflow_revision=workflow["revision"]
        )
        if (
            not workflow.get("unchanged")
            and workflow["revision"] != values.get("workflow_revision")
            and workflow["code"] != code
        ):
            # Edited on the canvas or by someone else since this conversation
            # last read or saved it. The saved agent wins over the working
            # copy. A working copy that only differs because it was never
            # saved (it failed validation, say) is not such a change.
            changed_code = code = workflow["code"]
            update.update(edit_history=[], validated_working_copy=None)
    if workflow is not None or values.get("workflow_id"):
        # A saved agent's change is applied when its turn ends; an unsaved
        # draft stays on offer until the user tests it.
        update["proposal"] = None
    notes = checklist = None
    if request.memory is not None:
        # The user can edit notes and tick checklist items between turns.
        if render_notes(request.memory.get("notes")) != render_notes(
            values.get("notes")
        ):
            notes = request.memory.get("notes") or {}
            update["notes"] = notes
        if render_checklist(request.memory.get("checklist")) != render_checklist(
            values.get("checklist")
        ):
            checklist = request.memory.get("checklist") or []
        update["checklist"] = request.memory.get("checklist") or []
    # Whoever had the conversation keeps it.
    # A starting choice tapped now gives it to that choice's specialist.
    who = holder(values)
    chosen = starting_holder(request.capability, mcp_names)
    if request.capability and chosen not in (ASSISTANT, who):
        who = chosen
        if who == BUILDER:
            update["question_cards"] = 0
    mode = values.get("mode", "assist")
    if who != BUILDER:
        mode = "assist"
    elif code:
        mode = "build"
    elif mode == "assist":
        mode = "plan"
    # A working copy the last turn changed but never got through validation
    # was not offered or saved. It still counts as a change, so that it is
    # offered once it passes.
    working = values.get("working_code")
    unfinished = (
        changed_code is None
        and bool(working)
        and working != (values.get("previous_code") or "")
        and (values.get("proposal") or {}).get("code") != working
    )
    update.update(
        holder=who,
        mode=mode,
        memory_base={
            "notes": update.get("notes", values.get("notes") or {}),
            "checklist": update.get("checklist", values.get("checklist") or []),
        },
        previous_code=values.get("previous_code") if unfinished else code,
        working_code=code,
        agent_messages=[
            HumanMessage(
                content=turn_message(
                    request=request.message,
                    changed_code=changed_code,
                    notes=notes,
                    checklist=checklist,
                )
            )
        ],
    )
    return update


async def run_step(graph, config: dict, session_id: UUID, request: BuilderStep | None):
    snapshot = await graph.aget_state(config)
    if request is None:
        if not snapshot.values:
            raise HTTPException(404, "Builder session not found")
        return present(snapshot, session_id)
    current = present(snapshot, session_id)
    values = snapshot.values
    if values.get("last_request_id") == str(request.request_id):
        # A replayed HTTP request must not append another message or resume twice.
        if current["pending"] or not snapshot.next:
            return current
        value = None  # Recover a checkpoint interrupted by a worker failure.
    else:
        if current["checkpoint"] != request.checkpoint:
            raise HTTPException(409, "Conversation changed; reload and try again")
        if values and values.get("harness_version") != HARNESS_VERSION:
            raise HTTPException(
                409, "This conversation is read-only. Start a new conversation."
            )
        updates = {"last_request_id": str(request.request_id)}
        if request.tools and request.tools != values.get("tools"):
            # Stored once per change, not copied into every checkpoint.
            updates["tools"] = request.tools
        if request.message is not None:
            if current["pending"]:
                raise HTTPException(
                    409,
                    "Respond to the pending questions or requirements before sending another message",
                )
            mcp_names = {spec["name"] for spec in request.tools}
            value = {
                **updates,
                "phase": "active",
                "validation_attempts": 0,
                "model_repair_attempts": 0,
                "idle_turns": 0,
                "pending_tool_calls": [],
                "receipts": [],
                "replace_approved": False,
                "messages": [
                    HumanMessage(content=request.message, id=str(request.request_id))
                ],
                **(
                    _later_turn(values, request, mcp_names)
                    if values.get("agent_messages")
                    else _first_turn(session_id, request, mcp_names)
                ),
            }
        elif request.resume is not None:
            pending = {item["id"]: item for item in current["pending"]}
            if set(request.resume) != set(pending):
                raise HTTPException(
                    409, "Pending request changed; reload and try again"
                )
            for key, answer in request.resume.items():
                try:
                    if pending[key]["kind"] == "questions":
                        validate_answers(pending[key]["questions"], answer)
                    elif pending[key]["kind"] == "plan_approval":
                        validate_plan_decision(pending[key]["brief_revision"], answer)
                    elif pending[key]["kind"] == "approval":
                        validate_tool_decision(answer)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            value = Command(resume=request.resume, update=updates)
        elif snapshot.next and not current["pending"]:
            value = None
        else:
            return current
    # Writing and validating a full agent can take a while. The SSE route
    # heartbeats every 15s, so a longer deadline is safe.
    async with asyncio.timeout(300):
        await graph.ainvoke(value, config={**config, "recursion_limit": 60})
    return present(await graph.aget_state(config), session_id)


def thread_id(organization_id: int, user_id, session_id) -> str:
    return f"workflow-builder:{organization_id}:{user_id}:{session_id}"


async def builder_step(
    session_id: UUID, organization_id: int, user_id: str, request: BuilderStep | None
):
    thread = thread_id(organization_id, user_id, session_id)
    model = BuilderChatModel(
        organization_id=organization_id,
        user_id=user_id,
    )
    async with db_client.builder_checkpointer(
        thread, **({"readonly": True} if request is None else {})
    ) as saver:
        config = {"configurable": {"thread_id": thread}}
        saved = await saver.aget_tuple(config)
        tools = (request.tools if request else []) or (
            saved.checkpoint["channel_values"].get("tools", []) if saved else []
        )
        graph = build_agent(model, saver, tools)
        return await run_step(graph, config, session_id, request)


async def stored_channel_values(
    session_id, organization_id: int, user_id
) -> dict | None:
    """Read a conversation's last checkpoint without building its graph.

    Used for conversations of any harness version: the public transcript and
    working copy keep the same channel names.
    """
    thread = thread_id(organization_id, user_id, session_id)
    async with db_client.builder_checkpointer(thread, readonly=True) as saver:
        saved = await saver.aget_tuple({"configurable": {"thread_id": thread}})
        return saved.checkpoint["channel_values"] if saved else None
