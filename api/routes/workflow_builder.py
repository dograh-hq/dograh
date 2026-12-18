from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from loguru import logger

from api.db.models import UserModel
from api.enums import PostHogEvent
from api.schemas.workflow_builder import (
    BuilderCancelResponse,
    BuilderConversationList,
    BuilderMemory,
    BuilderMemoryUpdate,
    BuilderRenameRequest,
    BuilderRevertResponse,
    BuilderSaveRequest,
    BuilderSaveResponse,
    BuilderSession,
    BuilderTurnRequest,
)
from api.services.authz.context import require
from api.services.authz.permissions import Perm
from api.services.posthog_tenant import capture_tenant_event
from api.services.workflow.builder import (
    conversation_session,
    open_workflow_builder,
    save_builder_draft,
)
from api.services.workflow.builder_runtime import conversations
from api.services.workflow.builder_runtime.execution import (
    admit_builder_turn,
    cancel_run,
    get_run,
    session_with_execution,
    stream_builder_run,
)

BuilderUser = Annotated[UserModel, Depends(require(Perm.WORKFLOWS_WRITE))]

router = APIRouter(prefix="/workflow/builder", tags=["Workflow Builder"])


async def _track(user, event: str, **properties) -> None:
    try:
        await capture_tenant_event(
            distinct_id=str(user.provider_id),
            event=event,
            organization_id=user.selected_organization_id,
            properties=properties,
        )
    except Exception:  # noqa: BLE001 -- analytics is best-effort
        logger.warning("Builder analytics event {} failed", event)


@router.post("/workflow/{workflow_id}/session", response_model=BuilderSession)
async def open_workflow_builder_session(
    workflow_id: int,
    user: BuilderUser,
    new: bool = Query(False, description="Start a new conversation now"),
):
    """Open the builder on an agent.

    Returns the user's current conversation for it. A conversation that has
    been idle past the limit, or that started on an older builder version, is
    closed and a new one is returned; `previous` then describes the old one.
    """
    session = await open_workflow_builder(user, workflow_id, new=new)
    return await session_with_execution(user, session.id, session=session)


@router.get("/conversations", response_model=BuilderConversationList)
async def list_builder_conversations(
    user: BuilderUser,
    workflow_id: int | None = Query(
        None, description="Omit to list conversations whose agent was never saved"
    ),
):
    """The caller's own builder conversations, newest first."""
    return BuilderConversationList(
        conversations=await conversations.list_for(user, workflow_id)
    )


@router.get("/workflow/{workflow_id}/memory", response_model=BuilderMemory)
async def get_builder_memory(workflow_id: int, user: BuilderUser):
    """The builder's notes and setup checklist for an agent."""
    return await conversations.get_memory(user, workflow_id)


@router.patch("/workflow/{workflow_id}/memory", response_model=BuilderMemory)
async def update_builder_memory(
    workflow_id: int, request: BuilderMemoryUpdate, user: BuilderUser
):
    return await conversations.update_memory(
        user,
        workflow_id,
        # Only the sections the request names; the others keep their text.
        notes=request.notes.model_dump(exclude_unset=True) if request.notes else None,
        checklist=request.checklist,
    )


@router.get("/{session_id}", response_model=BuilderSession)
async def get_builder_session(session_id: UUID, user: BuilderUser):
    return await session_with_execution(user, session_id)


@router.patch("/{session_id}", response_model=BuilderSession)
async def rename_builder_conversation(
    session_id: UUID, request: BuilderRenameRequest, user: BuilderUser
):
    await conversations.rename(user, session_id, request.title)
    return await session_with_execution(user, session_id)


@router.delete("/{session_id}", status_code=204)
async def delete_builder_conversation(session_id: UUID, user: BuilderUser):
    """Delete a conversation's transcript and checkpoints. The agent is unchanged."""
    await conversations.delete(user, session_id)


@router.post("/{session_id}/continue", response_model=BuilderSession)
async def continue_builder_conversation(session_id: UUID, user: BuilderUser):
    """Start a new conversation that opens with this one's summary."""
    row = await conversations.continue_from(user, session_id)
    session = await conversation_session(user, row)
    return await session_with_execution(user, session.id, session=session)


@router.post("/{session_id}/undo", response_model=BuilderRevertResponse)
async def undo_builder_edit(session_id: UUID, user: BuilderUser):
    """Undo the latest edit this conversation saved to the agent's draft."""
    workflow_id = await conversations.undo_last_save(user, session_id)
    await _track(
        user,
        PostHogEvent.BUILDER_UNDO,
        session_id=str(session_id),
        workflow_id=workflow_id,
    )
    return BuilderRevertResponse(workflow_id=workflow_id)


@router.post("/{session_id}/restore", response_model=BuilderRevertResponse)
async def restore_builder_start(session_id: UUID, user: BuilderUser):
    """Save the agent as it was before this conversation, as a new draft."""
    workflow_id = await conversations.restore_start(user, session_id)
    await _track(
        user,
        PostHogEvent.BUILDER_RESTORED,
        session_id=str(session_id),
        workflow_id=workflow_id,
    )
    return BuilderRevertResponse(workflow_id=workflow_id)


@router.post(
    "/{session_id}/turn",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def send_builder_turn(
    session_id: UUID, request: BuilderTurnRequest, user: BuilderUser
):
    if not user.selected_organization_id:
        raise HTTPException(403, "Select an organization first")

    run = await admit_builder_turn(user, session_id, request)
    return StreamingResponse(
        stream_builder_run(user, session_id, run["id"]),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get(
    "/{session_id}/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def get_builder_run_events(
    session_id: UUID,
    run_id: UUID,
    user: BuilderUser,
    after: int = Query(0, ge=0),
    last_event_id: str | None = Header(None),
):
    await get_run(user, session_id, run_id)
    if last_event_id is not None:
        try:
            after = max(after, int(last_event_id))
        except ValueError as exc:
            raise HTTPException(422, "Invalid event cursor") from exc
    return StreamingResponse(
        stream_builder_run(user, session_id, str(run_id), after),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{session_id}/runs/{run_id}/cancel", response_model=BuilderCancelResponse)
async def cancel_builder_run(session_id: UUID, run_id: UUID, user: BuilderUser):
    return await cancel_run(user, session_id, run_id)


@router.post("/{session_id}/save", response_model=BuilderSaveResponse)
async def save_builder_session(
    session_id: UUID, request: BuilderSaveRequest, user: BuilderUser
):
    return BuilderSaveResponse(
        workflow_id=await save_builder_draft(
            user, session_id, request.checkpoint, request.workflow_id
        )
    )
