"""Conversations per task: rollover, history, continue, undo and restore.

A conversation attached to an agent ends after a few idle hours or when the
harness version changes. It stays readable from its stored display transcript.
Durable facts live in the agent's notes and checklist, not in old chat.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from loguru import logger
from pydantic import ValidationError

from api.constants import (
    BUILDER_CHECKPOINT_RETENTION_DAYS,
    BUILDER_CONVERSATION_IDLE_HOURS,
)
from api.db import db_client
from api.mcp_server.auth import builder_mcp_user
from api.schemas.workflow_builder import BuilderNotes
from api.services.workflow.destinations import validate_workflow_destinations
from api.utils.workflow_revision import workflow_revision

from .context import fence_untrusted
from .receipts import changes_summary
from .registry import HARNESS_VERSION
from .tool_errors import tool_error

TITLE_CHARACTERS = 70
ACTIVE_RUN = {"queued", "running"}
ENDED = "This conversation has ended. Start a new conversation to continue."


def _scope(user) -> dict:
    if not user.selected_organization_id:
        raise HTTPException(403, "Select an organization first")
    return {"organization_id": user.selected_organization_id, "user_id": user.id}


def title_from(text: str) -> str:
    line = " ".join((text or "").split())
    if len(line) <= TITLE_CHARACTERS:
        return line
    return line[: TITLE_CHARACTERS - 1].rsplit(" ", 1)[0] + "…"


def expires_at(row: dict) -> datetime | None:
    """Only a conversation attached to an agent ends by idling.

    A draft that was never saved exists nowhere else, so its conversation stays
    open until the user starts another.
    """
    if row["status"] != "open" or row["workflow_id"] is None:
        return None
    return row["last_activity_at"] + timedelta(hours=BUILDER_CONVERSATION_IDLE_HOURS)


def is_writable(row: dict, *, now: datetime | None = None) -> bool:
    if row["status"] != "open" or row["harness_version"] != HARNESS_VERSION:
        return False
    deadline = expires_at(row)
    return deadline is None or (now or datetime.now(UTC)) < deadline


def conversation_summary(transcript: list[dict] | None, changes: dict | None) -> str:
    """What was asked and what changed, built from records with no model call."""
    messages = [item for item in transcript or [] if item.get("content")]
    requests = [item["content"] for item in messages if item["role"] == "user"]
    replies = [item["content"] for item in messages if item["role"] == "assistant"]

    def clip(text: str, limit: int) -> str:
        text = " ".join(text.split())
        return text if len(text) <= limit else text[: limit - 1] + "…"

    lines = []
    if requests:
        lines.append(f"First request: {clip(requests[0], 400)}")
        for later in requests[1:6]:
            lines.append(f"Then: {clip(later, 150)}")
    lines.append(f"What changed: {changes_summary(changes)}.")
    if replies:
        lines.append(f"Last reply: {clip(replies[-1], 300)}")
    return "\n".join(lines)


def describe(row: dict) -> dict:
    """The fields the interface needs to list or head a conversation."""
    return {
        "id": row["id"],
        "title": row["title"] or "Untitled conversation",
        "status": "open" if is_writable(row) else "closed",
        "read_only": not is_writable(row),
        "workflow_id": row["workflow_id"],
        "created_at": row["created_at"],
        "last_activity_at": row["last_activity_at"],
        "expires_at": expires_at(row),
        "changes_summary": changes_summary(row.get("changes")),
        "continued_from": row.get("continued_from"),
        "can_restore": bool(row.get("start_revision"))
        and row.get("start_revision") != row.get("end_revision")
        and row["workflow_id"] is not None,
        # Offered on the conversation that made the latest save, not in lists.
        "can_undo": row.get("undo_definition") is not None
        and bool(row.get("end_revision"))
        and row["workflow_id"] is not None,
    }


async def _has_active_run(user, conversation_id: str) -> bool:
    run = await db_client.latest_builder_run(
        **_scope(user), session_id=str(conversation_id)
    )
    return bool(run and run["status"] in ACTIVE_RUN)


async def is_live(user, row: dict) -> bool:
    """Open for writing, or still being worked on past its idle limit."""
    return is_writable(row) or await _has_active_run(user, row["id"])


async def get(user, conversation_id) -> dict:
    row = await db_client.get_builder_conversation(str(conversation_id), **_scope(user))
    if row is None:
        raise HTTPException(404, "Builder conversation not found")
    return row


async def _adopt_transcript(user, row: dict) -> dict:
    """Build the display transcript of a session from before conversations existed."""
    if row["transcript"] is not None:
        return row
    from .service import display_messages, stored_channel_values

    try:
        values = await stored_channel_values(row["id"], **_scope(user)) or {}
        transcript = display_messages(values.get("messages", []))
    except Exception:  # noqa: BLE001 -- an unreadable old checkpoint must not break history
        logger.warning("Could not read builder checkpoint for {}", row["id"])
        transcript = []
    first = next((item["content"] for item in transcript if item["role"] == "user"), "")
    return await db_client.update_builder_conversation(
        row["id"],
        **_scope(user),
        transcript=transcript,
        title=row["title"] or title_from(first) or "Earlier conversation",
        summary=conversation_summary(transcript, row.get("changes")),
    )


async def open_for_workflow(user, workflow_id: int, *, new: bool = False) -> dict:
    """The conversation to show for an agent, starting a new one when due."""
    scope = _scope(user)
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=scope["organization_id"]
    )
    if workflow is None:
        raise HTTPException(404, "Workflow not found")
    row = await db_client.open_builder_conversation(workflow_id, **scope)
    if row is not None and await _has_active_run(user, row["id"]):
        return row  # Work in progress outlives the idle limit.
    if row is not None and not new and is_writable(row):
        return row
    if (
        row is not None
        and not row["title"]
        and row["harness_version"] == HARNESS_VERSION
    ):
        # Opened but never used: reuse it instead of leaving empty rows behind.
        return await db_client.update_builder_conversation(
            row["id"], **scope, last_activity_at=datetime.now(UTC)
        )
    # Closing the old one and opening the new one happen together, so two tabs
    # opening the agent at once end up in the same conversation.
    return await db_client.start_builder_conversation(
        workflow_id,
        conversation_id=str(uuid4()),
        harness_version=HARNESS_VERSION,
        replacing=row["id"] if row else None,
        **scope,
    )


async def previous_for(user, row: dict) -> dict | None:
    """The conversation before this one, shown collapsed above a fresh one."""
    if row["workflow_id"] is None or row["title"]:
        return None
    rows = await db_client.list_builder_conversations(
        **_scope(user), workflow_id=row["workflow_id"], limit=2
    )
    for candidate in rows:
        if candidate["id"] != row["id"]:
            full = await db_client.get_builder_conversation(
                candidate["id"], **_scope(user)
            )
            return await _adopt_transcript(user, full)
    return None


async def for_turn(user, conversation_id, request, *, touch: bool = True) -> dict:
    """Admit a turn only into a conversation that can still be written to.

    ``touch=False`` only checks. The caller then calls ``touch_for_turn`` once
    the turn is admitted, so a refused message neither titles the conversation
    nor resets its idle timer.
    """
    scope = _scope(user)
    row = await db_client.get_builder_conversation(str(conversation_id), **scope)
    if row is None:
        if request.workflow_id is not None:
            # An agent's conversation is created by opening the builder on it.
            raise HTTPException(404, "Workflow builder session not found")
        if request.message is None:
            raise HTTPException(404, "Builder conversation not found")
        try:
            row = await db_client.create_builder_conversation(
                conversation_id=str(conversation_id),
                harness_version=HARNESS_VERSION,
                **scope,
            )
        except ValueError as exc:
            raise HTTPException(404, "Builder conversation not found") from exc
    if row["workflow_id"] != request.workflow_id:
        if row["workflow_id"] is None:
            raise HTTPException(404, "Workflow builder session not found")
        if request.workflow_id is None:
            raise HTTPException(
                409, "This agent was saved. Open the agent to continue building it."
            )
        raise HTTPException(404, "Workflow builder session not found")
    if not await is_live(user, row):
        raise HTTPException(409, ENDED)
    return await touch_for_turn(user, row, request) if touch else row


async def touch_for_turn(user, row: dict, request) -> dict:
    """An admitted turn is activity, and the first message names the conversation."""
    updates: dict = {"last_activity_at": datetime.now(UTC)}
    if request.message is not None and not row["title"]:
        updates["title"] = title_from(request.message)
    return (
        await db_client.update_builder_conversation(
            row["id"], **_scope(user), **updates
        )
        or row
    )


async def _memory_base(user, conversation_id) -> dict | None:
    """The notes and checklist this turn started from, kept in its checkpoint."""
    from .service import stored_channel_values

    try:
        values = await stored_channel_values(conversation_id, **_scope(user)) or {}
    except Exception:  # noqa: BLE001 -- without it the turn's copy is written whole
        logger.warning("Could not read builder checkpoint for {}", conversation_id)
        return None
    return values.get("memory_base")


def _turn_memory(session: dict, base: dict | None) -> tuple[dict | None, list | None]:
    """The note sections and the checklist a turn changed, or None for each.

    Notes and the checklist are shared by everyone who can open the agent, so
    a turn writes back only what it changed. What it left alone keeps whatever
    a teammate saved while it ran.
    """
    notes = session.get("notes") or {}
    checklist = [
        {key: value for key, value in item.items() if key != "href"}
        for item in session.get("checklist") or []
    ]
    if base is None:
        return notes, checklist
    before = base.get("notes") or {}
    changed = {
        key: notes.get(key) or ""
        for key in {*notes, *before}
        if (notes.get(key) or "") != (before.get(key) or "")
    }

    def said(items: list[dict]) -> list[tuple]:
        return [
            (
                item.get("id"),
                item.get("text"),
                item.get("kind") or "other",
                item.get("status") or "open",
            )
            for item in items
        ]

    same = said(checklist) == said(base.get("checklist") or [])
    return changed or None, None if same else checklist


async def record_session(user, conversation_id, session: dict) -> None:
    """Store what the user saw, so history never depends on a checkpoint."""
    scope = _scope(user)
    transcript = session.get("messages") or []
    changes = session.get("changes") or {}
    try:
        await db_client.update_builder_conversation(
            str(conversation_id),
            **scope,
            transcript=transcript,
            changes=changes,
            summary=conversation_summary(transcript, changes),
            last_activity_at=datetime.now(UTC),
        )
        if session.get("workflow_id"):
            notes, checklist = _turn_memory(
                session, await _memory_base(user, conversation_id)
            )
            if notes or checklist is not None:
                await db_client.save_builder_agent_memory(
                    session["workflow_id"],
                    organization_id=scope["organization_id"],
                    notes=notes,
                    checklist=checklist,
                )
    except Exception:  # noqa: BLE001 -- history is secondary to the turn's own result
        logger.exception("Could not record builder conversation {}", conversation_id)


async def list_for(user, workflow_id: int | None) -> list[dict]:
    scope = _scope(user)
    if workflow_id is not None and (
        await db_client.get_workflow(
            workflow_id, organization_id=scope["organization_id"]
        )
        is None
    ):
        raise HTTPException(404, "Workflow not found")
    rows = await db_client.list_builder_conversations(**scope, workflow_id=workflow_id)
    result = []
    for row in rows:
        if not row["title"]:
            full = await db_client.get_builder_conversation(row["id"], **scope)
            row = await _adopt_transcript(user, full)
        result.append(describe(row))
    return result


async def read_only_session(user, row: dict) -> dict:
    """A closed conversation as it was shown, with nothing left to answer."""
    row = await _adopt_transcript(user, row)
    return {
        "id": row["id"],
        "workflow_id": row["workflow_id"],
        "messages": row["transcript"] or [],
        "changes": row.get("changes") or {},
    }


async def carried_draft(user, row: dict) -> str | None:
    """The unsaved draft of an earlier conversation, to continue working on it."""
    from .service import stored_channel_values

    if row["workflow_id"] is not None:
        return None  # A saved agent is read from the agent itself.
    try:
        values = await stored_channel_values(row["id"], **_scope(user)) or {}
    except Exception:  # noqa: BLE001 -- an unreadable checkpoint only loses the carry-over
        logger.warning("Could not read builder checkpoint for {}", row["id"])
        return None
    proposal = values.get("proposal") or values.get("candidate") or {}
    return values.get("working_code") or proposal.get("code") or None


async def continue_from(user, conversation_id) -> dict:
    """Start a new conversation that opens with the old one's summary."""
    scope = _scope(user)
    source = await _adopt_transcript(user, await get(user, conversation_id))
    if await _has_active_run(user, source["id"]):
        raise HTTPException(409, "Stop the builder before continuing elsewhere")
    if source["workflow_id"] is not None:
        await db_client.close_builder_conversations(source["workflow_id"], **scope)
    elif source["status"] == "open":
        await db_client.update_builder_conversation(
            source["id"], **scope, status="closed", closed_at=datetime.now(UTC)
        )
    return await db_client.create_builder_conversation(
        conversation_id=str(uuid4()),
        workflow_id=source["workflow_id"],
        harness_version=HARNESS_VERSION,
        continued_from=source["id"],
        **scope,
    )


async def continuation_context(user, row: dict) -> tuple[str | None, str | None]:
    """Summary and carried draft for the first turn of a continued conversation."""
    if not row.get("continued_from"):
        return None, None
    source = await db_client.get_builder_conversation(
        row["continued_from"], **_scope(user)
    )
    if source is None:
        return None, None
    source = await _adopt_transcript(user, source)
    return (
        source["summary"]
        or conversation_summary(source["transcript"], source.get("changes")),
        await carried_draft(user, source),
    )


async def rename(user, conversation_id, title: str) -> dict:
    row = await db_client.update_builder_conversation(
        str(conversation_id), **_scope(user), title=title.strip()
    )
    if row is None:
        raise HTTPException(404, "Builder conversation not found")
    return row


async def delete(user, conversation_id) -> None:
    try:
        found = await db_client.delete_builder_conversation(
            str(conversation_id), **_scope(user)
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not found:
        raise HTTPException(404, "Builder conversation not found")


async def note_saved(
    user, conversation_id, *, workflow_id: int, before: dict | None, after: dict
) -> None:
    """Remember what this conversation saved, for undo, restore and change detection."""
    scope = _scope(user)
    row = await db_client.get_builder_conversation(str(conversation_id), **scope)
    if row is None:
        return
    updates: dict = {
        "workflow_id": workflow_id,
        "end_revision": workflow_revision(after),
        "undo_definition": before,
    }
    if row["start_revision"] is None and before is not None:
        updates.update(
            start_revision=workflow_revision(before), start_definition=before
        )
    await db_client.update_builder_conversation(row["id"], **scope, **updates)


async def _revert(user, conversation_id, definition_key: str, missing: str) -> int:
    scope = _scope(user)
    row = await get(user, conversation_id)
    if row["workflow_id"] is None or row.get(definition_key) is None:
        raise HTTPException(409, missing)
    if await _has_active_run(user, row["id"]):
        raise HTTPException(409, "Stop the builder before changing the agent")
    workflow = await db_client.get_workflow(
        row["workflow_id"], organization_id=scope["organization_id"]
    )
    if workflow is None:
        raise HTTPException(404, "Workflow not found")
    current = workflow_revision(workflow.workflow_definition)
    if definition_key == "undo_definition" and current != row["end_revision"]:
        raise HTTPException(
            409, "The agent changed after this edit, so it can no longer be undone."
        )
    if errors := await validate_workflow_destinations(row[definition_key]):
        raise HTTPException(409, errors[0]["message"])
    try:
        await db_client.save_workflow_draft(
            row["workflow_id"],
            workflow_definition=row[definition_key],
            expected_workflow_revision=current,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    # Every open conversation must read the agent again on its next turn.
    await db_client.forget_builder_saves(
        row["workflow_id"], organization_id=scope["organization_id"]
    )
    return row["workflow_id"]


async def undo_last_save(user, conversation_id) -> int:
    return await _revert(
        user, conversation_id, "undo_definition", "There is no builder edit to undo."
    )


async def restore_start(user, conversation_id) -> int:
    """Save the agent as it was before this conversation, as a new draft."""
    return await _revert(
        user,
        conversation_id,
        "start_definition",
        "This conversation did not change the agent.",
    )


SWEEP_BATCH = 200
SWEEP_BATCHES = 25


async def sweep_checkpoints() -> int:
    """Retention: closed conversations keep their transcript, not their checkpoints.

    A backlog is worked through in batches, up to a cap that keeps one run
    inside its job timeout.
    """
    cutoff = datetime.now(UTC) - timedelta(days=BUILDER_CHECKPOINT_RETENTION_DAYS)
    total = 0
    for _ in range(SWEEP_BATCHES):
        count = await db_client.expire_builder_checkpoints(
            closed_before=cutoff, limit=SWEEP_BATCH
        )
        total += count
        if count < SWEEP_BATCH:
            break
    return total


# ---------------------------------------------------------------------------
# The model's access to earlier conversations
# ---------------------------------------------------------------------------


async def past_conversations(*, workflow_id: int | None, current_id: str | None):
    user = builder_mcp_user.get()
    if user is None:
        return tool_error(
            "Earlier conversations are not available here.",
            kind="fatal",
            code="unavailable",
        )
    rows = await db_client.list_builder_conversations(
        **_scope(user), workflow_id=workflow_id, limit=11
    )
    result = []
    for row in rows:
        if row["id"] == current_id:
            continue
        if not row["title"]:
            full = await db_client.get_builder_conversation(row["id"], **_scope(user))
            row = await _adopt_transcript(user, full)
        result.append(
            {
                "id": row["id"],
                "title": row["title"],
                "date": row["last_activity_at"].date().isoformat(),
                "changed": changes_summary(row.get("changes")),
                "summary": row.get("summary") or "",
            }
        )
    return {"conversations": result[:10]}


async def past_conversation_page(
    conversation_id: str, *, workflow_id: int | None, offset: int, limit: int
):
    user = builder_mcp_user.get()
    if user is None:
        return tool_error(
            "Earlier conversations are not available here.",
            kind="fatal",
            code="unavailable",
        )
    try:
        UUID(str(conversation_id))
    except ValueError:
        return tool_error(
            "Use an id from read_past_conversation without arguments.",
            code="unknown_conversation",
        )
    row = await db_client.get_builder_conversation(str(conversation_id), **_scope(user))
    if row is None or row["workflow_id"] != workflow_id:
        return tool_error(
            "No such conversation for this agent. List them by calling "
            "read_past_conversation without arguments.",
            code="unknown_conversation",
        )
    row = await _adopt_transcript(user, row)
    text = "\n".join(
        f"{item['role']}: {item['content']}"
        for item in row["transcript"] or []
        if item.get("content")
    )
    end = min(offset + limit, len(text))
    return {
        "title": row["title"],
        "date": row["last_activity_at"].date().isoformat(),
        "content": fence_untrusted("read_past_conversation", text[offset:end]),
        "characters": len(text),
        "next_offset": end if end < len(text) else None,
    }


# ---------------------------------------------------------------------------
# Agent notes and setup checklist, as the user reads and edits them
# ---------------------------------------------------------------------------


async def get_memory(user, workflow_id: int) -> dict:
    from .service import present_checklist

    scope = _scope(user)
    if (
        await db_client.get_workflow(
            workflow_id, organization_id=scope["organization_id"]
        )
        is None
    ):
        raise HTTPException(404, "Workflow not found")
    memory = await db_client.get_builder_agent_memory(
        workflow_id, organization_id=scope["organization_id"]
    )
    return {
        "notes": memory["notes"] or {},
        "checklist": present_checklist(memory["checklist"]),
    }


async def update_memory(
    user,
    workflow_id: int,
    *,
    notes: dict | None = None,
    checklist: dict[str, str] | None = None,
) -> dict:
    """The user edits notes or ticks checklist items; the next turn reads them.

    ``notes`` holds the sections being edited; the others keep their text.
    """
    scope = _scope(user)
    current = await get_memory(user, workflow_id)
    if notes:
        try:
            # The size limit is on the notes as a whole.
            BuilderNotes.model_validate({**current["notes"], **notes})
        except ValidationError as exc:
            raise HTTPException(422, exc.errors()[0]["msg"]) from exc
    items = None
    if checklist is not None:
        unknown = set(checklist) - {item["id"] for item in current["checklist"]}
        if unknown:
            raise HTTPException(404, "Checklist item not found")
        items = [
            {
                **{key: value for key, value in item.items() if key != "href"},
                "status": checklist.get(item["id"], item["status"]),
            }
            for item in current["checklist"]
        ]
    await db_client.save_builder_agent_memory(
        workflow_id,
        organization_id=scope["organization_id"],
        notes=notes,
        checklist=items,
    )
    return await get_memory(user, workflow_id)
