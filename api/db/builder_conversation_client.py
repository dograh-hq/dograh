"""Builder conversations and per-agent builder memory, scoped to their owner.

Conversations are private to the user who had them, so every read and write
takes both the organisation and the user. Two writes are not per user, on
purpose: ``forget_builder_saves`` clears the undo state of every user's
conversations for an agent that changed, and the retention sweep works across
organisations. Agent memory is shared by everyone in the organisation who can
open the agent.
"""

from datetime import UTC, datetime

from sqlalchemy import delete, func, not_, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert

from api.db.base_client import BaseDBClient
from api.db.models import (
    BuilderAgentMemoryModel,
    BuilderConversationModel,
    BuilderRunModel,
    CheckpointBlobModel,
    CheckpointModel,
    CheckpointWriteModel,
    WorkflowModel,
)

# Large columns that list views never need.
_HEAVY = ("transcript", "start_definition", "undo_definition")
_EDITABLE = frozenset(
    {
        "title",
        "summary",
        "status",
        "turn_trace",
        "start_revision",
        "start_definition",
        "end_revision",
        "undo_definition",
        "changes",
        "transcript",
        "last_activity_at",
        "closed_at",
        "workflow_id",
    }
)


def _conversation(row: BuilderConversationModel, *, heavy: bool = True) -> dict:
    return {
        column.name: getattr(row, column.name)
        for column in row.__table__.columns
        if heavy or column.name not in _HEAVY
    }


def _thread(row: BuilderConversationModel) -> str:
    return f"workflow-builder:{row.organization_id}:{row.user_id}:{row.id}"


async def _lock(session, key: str) -> None:
    """Hold a named lock until the transaction ends."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
    )


def admission_lock_key(organization_id: int, user_id: int, session_id: str) -> str:
    """Shared by run admission and conversation deletion, so they take turns."""
    return f"builder-admission:{organization_id}:{user_id}:{session_id}"


def _merged_notes(notes: dict | None, base: dict, stored: dict) -> dict | None:
    """The stored notes with the sections the writer changed, or None if none."""
    if notes is None:
        return None
    changed = {
        key
        for key in set(notes) | set(base)
        # A section that is absent and one that is empty are the same thing.
        if (notes.get(key) or "") != (base.get(key) or "")
    }
    if not changed:
        return None
    merged = dict(stored)
    for key in changed:
        merged[key] = notes.get(key) or ""
    return merged


def _item(item: dict) -> tuple:
    """What a checklist item says, whatever optional keys it carries."""
    return (item.get("text"), item.get("kind") or "other", item.get("status") or "open")


def _merged_checklist(checklist: list | None, base: list, stored: list) -> list | None:
    """The writer's checklist, keeping the stored copy of items it left alone."""
    if checklist is None:
        return None
    before = {item.get("id"): _item(item) for item in base}
    if [(item.get("id"), _item(item)) for item in checklist] == list(before.items()):
        return None
    now = {item.get("id"): item for item in stored}
    merged = [
        now[item.get("id")]
        if item.get("id") in now and before.get(item.get("id")) == _item(item)
        else item
        for item in checklist
    ]
    kept = {item.get("id") for item in merged}
    # Items someone else added since the writer read the list.
    merged += [
        item
        for item in stored
        if item.get("id") not in kept and item.get("id") not in before
    ]
    return merged


class BuilderConversationClient(BaseDBClient):
    def _owned(self, organization_id: int, user_id: int):
        return (
            BuilderConversationModel.organization_id == organization_id,
            BuilderConversationModel.user_id == user_id,
        )

    async def create_builder_conversation(
        self,
        *,
        conversation_id: str,
        organization_id: int,
        user_id: int,
        harness_version: int,
        workflow_id: int | None = None,
        continued_from: str | None = None,
        title: str = "",
    ) -> dict:
        """Create a conversation, or return the caller's existing one with that id."""
        async with self.async_session() as session:
            if workflow_id is not None:
                # The agent must belong to the caller's organisation.
                owner = await session.scalar(
                    select(WorkflowModel.organization_id).where(
                        WorkflowModel.id == workflow_id
                    )
                )
                if owner != organization_id:
                    raise ValueError("Workflow not found")
            await session.execute(
                insert(BuilderConversationModel)
                .values(
                    id=conversation_id,
                    organization_id=organization_id,
                    user_id=user_id,
                    workflow_id=workflow_id,
                    harness_version=harness_version,
                    continued_from=continued_from,
                    title=title[:200],
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            row = await session.scalar(
                select(BuilderConversationModel).where(
                    BuilderConversationModel.id == conversation_id,
                    *self._owned(organization_id, user_id),
                )
            )
            if row is None:
                await session.rollback()
                raise ValueError("Conversation belongs to someone else")
            # Read the row before committing: commit expires loaded
            # attributes, and reloading them is not possible afterwards.
            conversation = _conversation(row)
            await session.commit()
            return conversation

    async def get_builder_conversation(
        self, conversation_id: str, *, organization_id: int, user_id: int
    ) -> dict | None:
        async with self.async_session() as session:
            row = await session.scalar(
                select(BuilderConversationModel).where(
                    BuilderConversationModel.id == str(conversation_id),
                    *self._owned(organization_id, user_id),
                )
            )
            return _conversation(row) if row else None

    async def open_builder_conversation(
        self, workflow_id: int, *, organization_id: int, user_id: int
    ) -> dict | None:
        """The user's newest open conversation for an agent, if any."""
        async with self.async_session() as session:
            row = await session.scalar(
                select(BuilderConversationModel)
                .where(
                    BuilderConversationModel.workflow_id == workflow_id,
                    BuilderConversationModel.status == "open",
                    *self._owned(organization_id, user_id),
                )
                .order_by(BuilderConversationModel.last_activity_at.desc())
                .limit(1)
            )
            return _conversation(row) if row else None

    async def start_builder_conversation(
        self,
        workflow_id: int,
        *,
        conversation_id: str,
        organization_id: int,
        user_id: int,
        harness_version: int,
        replacing: str | None = None,
    ) -> dict:
        """Close the user's open conversations for an agent and open a new one.

        ``replacing`` is the open conversation the caller saw, or None when it
        saw none. Two tabs deciding at the same moment take turns here: the
        second finds the conversation the first just opened and returns it, so
        an agent never ends up with two open conversations for one user.
        """
        async with self.async_session() as session:
            owner = await session.scalar(
                select(WorkflowModel.organization_id).where(
                    WorkflowModel.id == workflow_id
                )
            )
            if owner != organization_id:
                raise ValueError("Workflow not found")
            await _lock(
                session,
                f"builder-conversation:{organization_id}:{user_id}:{workflow_id}",
            )
            newest = await session.scalar(
                select(BuilderConversationModel)
                .where(
                    BuilderConversationModel.workflow_id == workflow_id,
                    BuilderConversationModel.status == "open",
                    *self._owned(organization_id, user_id),
                )
                .order_by(BuilderConversationModel.last_activity_at.desc())
                .limit(1)
            )
            if newest is not None and newest.id != replacing:
                return _conversation(newest)
            await session.execute(
                update(BuilderConversationModel)
                .where(
                    BuilderConversationModel.workflow_id == workflow_id,
                    BuilderConversationModel.status == "open",
                    *self._owned(organization_id, user_id),
                )
                .values(status="closed", closed_at=datetime.now(UTC))
            )
            row = BuilderConversationModel(
                id=conversation_id,
                organization_id=organization_id,
                user_id=user_id,
                workflow_id=workflow_id,
                harness_version=harness_version,
            )
            session.add(row)
            await session.flush()
            await session.refresh(row)
            conversation = _conversation(row)
            await session.commit()
            return conversation

    async def list_builder_conversations(
        self,
        *,
        organization_id: int,
        user_id: int,
        workflow_id: int | None,
        limit: int = 30,
        started_only: bool = True,
    ) -> list[dict]:
        """Newest first. ``workflow_id=None`` lists conversations with no saved agent."""
        async with self.async_session() as session:
            query = select(BuilderConversationModel).where(
                *self._owned(organization_id, user_id),
                BuilderConversationModel.workflow_id == workflow_id
                if workflow_id is not None
                else BuilderConversationModel.workflow_id.is_(None),
            )
            if started_only:
                # A conversation that was opened but never used is not history.
                # Adopted sessions have no title until first listed.
                query = query.where(
                    (BuilderConversationModel.title != "")
                    | (BuilderConversationModel.harness_version == 1)
                )
            rows = await session.scalars(
                query.order_by(BuilderConversationModel.last_activity_at.desc()).limit(
                    limit
                )
            )
            return [_conversation(row, heavy=False) for row in rows]

    async def update_builder_conversation(
        self, conversation_id: str, *, organization_id: int, user_id: int, **fields
    ) -> dict | None:
        unknown = set(fields) - _EDITABLE
        if unknown:
            raise ValueError(f"Cannot update {sorted(unknown)}")
        if "title" in fields:
            fields["title"] = fields["title"][:200]
        async with self.async_session() as session:
            if fields.get("workflow_id") is not None:
                owner = await session.scalar(
                    select(WorkflowModel.organization_id).where(
                        WorkflowModel.id == fields["workflow_id"]
                    )
                )
                if owner != organization_id:
                    raise ValueError("Workflow not found")
            row = await session.scalar(
                select(BuilderConversationModel)
                .where(
                    BuilderConversationModel.id == str(conversation_id),
                    *self._owned(organization_id, user_id),
                )
                .with_for_update()
            )
            if row is None:
                return None
            for key, value in fields.items():
                setattr(row, key, value)
            # Flush so the snapshot is what the database holds, then read it
            # before commit expires the row.
            await session.flush()
            conversation = _conversation(row)
            await session.commit()
            return conversation

    async def close_builder_conversations(
        self,
        workflow_id: int,
        *,
        organization_id: int,
        user_id: int,
        except_id: str | None = None,
    ) -> None:
        """An agent has one open conversation per user; close the others."""
        async with self.async_session() as session:
            statement = (
                update(BuilderConversationModel)
                .where(
                    BuilderConversationModel.workflow_id == workflow_id,
                    BuilderConversationModel.status == "open",
                    *self._owned(organization_id, user_id),
                )
                .values(status="closed", closed_at=datetime.now(UTC))
            )
            if except_id is not None:
                statement = statement.where(BuilderConversationModel.id != except_id)
            await session.execute(statement)
            await session.commit()

    async def forget_builder_saves(
        self, workflow_id: int, *, organization_id: int
    ) -> None:
        """The agent changed outside the builder: no conversation's save is current."""
        async with self.async_session() as session:
            await session.execute(
                update(BuilderConversationModel)
                .where(
                    BuilderConversationModel.workflow_id == workflow_id,
                    BuilderConversationModel.organization_id == organization_id,
                )
                .values(end_revision=None, undo_definition=None)
            )
            await session.commit()

    async def _delete_checkpoints(self, session, thread: str) -> None:
        for table in (CheckpointWriteModel, CheckpointBlobModel, CheckpointModel):
            await session.execute(delete(table).where(table.thread_id == thread))

    async def delete_builder_conversation(
        self, conversation_id: str, *, organization_id: int, user_id: int
    ) -> bool:
        """Remove the transcript, checkpoints and run history. The agent is untouched."""
        async with self.async_session() as session:
            # Admission holds the same lock while it checks that the
            # conversation exists, so a turn is admitted before this delete
            # (and refuses it) or after (and is refused).
            await _lock(
                session,
                admission_lock_key(organization_id, user_id, str(conversation_id)),
            )
            row = await session.scalar(
                select(BuilderConversationModel)
                .where(
                    BuilderConversationModel.id == str(conversation_id),
                    *self._owned(organization_id, user_id),
                )
                .with_for_update()
            )
            if row is None:
                return False
            active = await session.scalar(
                select(func.count())
                .select_from(BuilderRunModel)
                .where(
                    BuilderRunModel.organization_id == organization_id,
                    BuilderRunModel.user_id == user_id,
                    BuilderRunModel.session_id == row.id,
                    BuilderRunModel.status.in_(("queued", "running")),
                )
            )
            if active:
                raise ValueError("Stop the builder before deleting this conversation")
            await self._delete_checkpoints(session, _thread(row))
            await session.execute(
                delete(BuilderRunModel).where(
                    BuilderRunModel.organization_id == organization_id,
                    BuilderRunModel.user_id == user_id,
                    BuilderRunModel.session_id == row.id,
                )
            )
            await session.delete(row)
            await session.commit()
            return True

    async def expire_builder_checkpoints(
        self, *, closed_before: datetime, limit: int = 200
    ) -> int:
        """Delete checkpoints of long-closed conversations; keep their transcripts."""
        async with self.async_session() as session:
            rows = (
                await session.scalars(
                    select(BuilderConversationModel)
                    .where(
                        BuilderConversationModel.status == "closed",
                        BuilderConversationModel.checkpoints_deleted_at.is_(None),
                        BuilderConversationModel.closed_at < closed_before,
                        # Without a stored transcript the checkpoint is the
                        # only copy of the conversation.
                        BuilderConversationModel.transcript.is_not(None),
                        # A draft that was never saved as an agent exists only
                        # in its checkpoint, and "Continue" reads it from
                        # there. It is kept until the user deletes the
                        # conversation.
                        or_(
                            BuilderConversationModel.workflow_id.is_not(None),
                            not_(
                                or_(
                                    BuilderConversationModel.changes.has_key("drafts"),
                                    BuilderConversationModel.changes.has_key("edits"),
                                )
                            ),
                        ),
                    )
                    .order_by(BuilderConversationModel.closed_at)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for row in rows:
                await self._delete_checkpoints(session, _thread(row))
                row.checkpoints_deleted_at = datetime.now(UTC)
            await session.commit()
            return len(rows)

    async def get_builder_agent_memory(
        self, workflow_id: int, *, organization_id: int
    ) -> dict:
        async with self.async_session() as session:
            row = await session.scalar(
                select(BuilderAgentMemoryModel).where(
                    BuilderAgentMemoryModel.workflow_id == workflow_id,
                    BuilderAgentMemoryModel.organization_id == organization_id,
                )
            )
            return {
                "notes": dict(row.notes or {}) if row else {},
                "checklist": list(row.checklist or []) if row else [],
                "updated_at": row.updated_at if row else None,
            }

    async def save_builder_agent_memory(
        self,
        workflow_id: int,
        *,
        organization_id: int,
        notes: dict | None = None,
        checklist: list | None = None,
        base: dict | None = None,
    ) -> dict:
        """Write the given parts; a part left as None keeps its stored value.

        ``base`` is the memory the writer started from. With it, only what the
        writer changed is written, onto what is stored now: a note section or
        checklist item it left alone keeps whatever someone else saved in the
        meantime. Without it the given parts replace the stored ones.
        """
        async with self.async_session() as session:
            owner = await session.scalar(
                select(WorkflowModel.organization_id).where(
                    WorkflowModel.id == workflow_id
                )
            )
            if owner != organization_id:
                raise ValueError("Workflow not found")
            await _lock(session, f"builder-memory:{workflow_id}")
            row = await session.scalar(
                select(BuilderAgentMemoryModel).where(
                    BuilderAgentMemoryModel.workflow_id == workflow_id,
                    BuilderAgentMemoryModel.organization_id == organization_id,
                )
            )
            if base is not None:
                notes = _merged_notes(
                    notes, base.get("notes") or {}, dict(row.notes or {}) if row else {}
                )
                checklist = _merged_checklist(
                    checklist,
                    base.get("checklist") or [],
                    list(row.checklist or []) if row else [],
                )
            values: dict = {}
            if notes is not None:
                values["notes"] = notes
            if checklist is not None:
                values["checklist"] = checklist
            if values or base is None:
                values["updated_at"] = datetime.now(UTC)
                statement = insert(BuilderAgentMemoryModel).values(
                    workflow_id=workflow_id, organization_id=organization_id, **values
                )
                await session.execute(
                    statement.on_conflict_do_update(
                        index_elements=["workflow_id"], set_=values
                    )
                )
            await session.commit()
        return await self.get_builder_agent_memory(
            workflow_id, organization_id=organization_id
        )
