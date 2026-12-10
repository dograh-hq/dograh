"""Dograh-owned builder orchestration and authenticated in-process MCP tools."""

import asyncio
import json
from contextlib import aclosing
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException
from fastmcp import Client
from loguru import logger

from api.db import db_client
from api.db.models import UserModel
from api.db.workflow_builder import BuilderBusy
from api.enums import PostHogEvent
from api.mcp_server.auth import builder_mcp_operation, builder_mcp_user
from api.mcp_server.server import mcp
from api.mcp_server.tools._workflow_projection import project_workflow_to_sdk_view
from api.schemas.workflow_builder import (
    BuilderChecklistItem,
    BuilderConversation,
    BuilderNotes,
    BuilderSession,
    BuilderTurnRequest,
)
from api.services.observability.trace_payloads import trace_json
from api.services.posthog_tenant import capture_tenant_event
from api.services.workflow.builder_runtime import conversations
from api.services.workflow.builder_runtime.errors import BuilderModelError
from api.services.workflow.builder_runtime.progress import progress_queue
from api.services.workflow.builder_runtime.registry import (
    relayed_tool_names,
    tool_entry,
)
from api.services.workflow.builder_runtime.schemas import SKIPPED, BuilderStep
from api.services.workflow.builder_runtime.service import (
    builder_step,
    present_checklist,
)
from api.services.workflow.builder_runtime.tool_errors import (
    from_tool_failure,
    tool_error,
)
from api.services.workflow.builder_runtime.tracing import (
    builder_trace,
    record_tool_error,
    record_turn_event,
    sensitive_tool_output,
    trace_parent,
)
from api.services.workflow.builder_validation import preview_workflow_code
from api.services.workflow.layout import reconcile_positions
from api.utils.workflow_revision import workflow_revision

BUILDER_TOOLS = relayed_tool_names()
# Harness-run tools have no registry entry of their own.
TOOL_PROGRESS = {
    "preview_workflow": "Validating your agent…",
    "create_tool": "Creating your approved integration…",
    "update_tool": "Updating your approved integration…",
    "update_agent_settings": "Applying your approved settings…",
}


def _progress(name: str, arguments: dict) -> str:
    if name == "update_agent_settings" and arguments.get("dry_run"):
        return "Preparing a settings change for approval…"
    entry = tool_entry(name)
    return TOOL_PROGRESS.get(name) or (entry.progress if entry else "") or ("Working…")


async def local_step(
    user: UserModel, session_id: UUID, body: dict | None = None
) -> dict:
    if not user.selected_organization_id:
        raise HTTPException(403, "Select an organization first")
    try:
        return await builder_step(
            session_id,
            user.selected_organization_id,
            str(user.id),
            BuilderStep.model_validate(body) if body is not None else None,
        )
    except HTTPException:
        raise
    except BuilderBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(504, "Builder timed out. Resume to retry.") from exc
    except Exception:
        logger.exception("Workflow builder step failed")
        raise HTTPException(
            503,
            "Builder is unavailable. Check Dograh's model and checkpoint configuration.",
        )


async def load_session(user, session_id) -> BuilderSession:
    return BuilderSession.model_validate(await local_step(user, session_id))


async def _local_step_events(user, session_id, body):
    """Stream local activity while the checkpointed step is running."""
    queue = asyncio.Queue()

    async def run():
        token = progress_queue.set((asyncio.get_running_loop(), queue))
        try:
            state = await local_step(user, session_id, body)
            queue.put_nowait(
                {
                    "type": "session",
                    "session": BuilderSession.model_validate(state).model_dump(
                        mode="json"
                    ),
                }
            )
        finally:
            progress_queue.reset(token)
            queue.put_nowait(None)

    task = asyncio.create_task(run())
    try:
        while (event := await queue.get()) is not None:
            yield event
        await task  # Propagate failures through the existing public error handling.
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def conversation_session(
    user, row: dict, *, session: BuilderSession | None = None, active: bool = False
) -> BuilderSession:
    """A conversation as the interface shows it: live while open, stored once closed.

    ``active`` is a turn still running in it. That keeps it live past its idle
    limit, so the work in progress is shown and not the last stored transcript.
    """
    live = conversations.is_writable(row) or session is not None or active
    if session is None and live:
        try:
            session = await load_session(user, UUID(row["id"]))
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            # The row exists before the first message, so refreshes and
            # concurrent tabs share one conversation.
            session = BuilderSession(id=UUID(row["id"]))
    if session is None:
        session = BuilderSession.model_validate(
            await conversations.read_only_session(user, row)
        )
    session.conversation = BuilderConversation.model_validate(
        conversations.describe(row)
    )
    if row["workflow_id"] is not None:
        session.workflow_id = session.workflow_id or row["workflow_id"]
        # Notes and the checklist belong to the agent; show what is stored now,
        # including what the user edited since the last turn.
        memory = await db_client.get_builder_agent_memory(
            row["workflow_id"], organization_id=user.selected_organization_id
        )
        if memory["updated_at"] is not None:
            session.notes = BuilderNotes.model_validate(memory["notes"] or {})
            session.checklist = [
                BuilderChecklistItem.model_validate(item)
                for item in present_checklist(memory["checklist"])
            ]
    previous = await conversations.previous_for(user, row)
    if previous is not None:
        session.previous = BuilderConversation.model_validate(
            conversations.describe(previous)
        )
    return session


async def open_workflow_builder(
    user, workflow_id: int, *, new: bool = False
) -> BuilderSession:
    if not user.selected_organization_id:
        raise HTTPException(403, "Select an organization first")
    row = await conversations.open_for_workflow(user, workflow_id, new=new)
    run = await db_client.latest_builder_run(
        organization_id=user.selected_organization_id,
        user_id=user.id,
        session_id=row["id"],
    )
    return await conversation_session(
        user, row, active=bool(run and run["status"] in conversations.ACTIVE_RUN)
    )


async def load_builder_workflow(user, session_id: UUID, workflow_id: int):
    if not user.selected_organization_id:
        raise HTTPException(403, "Select an organization first")
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    row = await db_client.get_builder_conversation(
        str(session_id),
        organization_id=user.selected_organization_id,
        user_id=user.id,
    )
    if workflow is None or row is None or row["workflow_id"] != workflow_id:
        raise HTTPException(404, "Workflow builder session not found")
    return workflow


async def call_builder_tool(
    client, name: str, arguments: dict, *, operation_id: str | None = None
) -> dict:
    if name not in BUILDER_TOOLS:
        return tool_error(
            "This tool is not available to the builder.",
            kind="fatal",
            code="not_allowed",
        )
    if name == "get_voice_prompting_guide":
        # Saved checkpoints may still contain arguments from the staged guide.
        arguments = {
            key: value
            for key, value in arguments.items()
            if key not in {"stage", "node_type"}
        }
    entry = tool_entry(name)
    token = builder_mcp_operation.set(operation_id)
    sensitive = sensitive_tool_output.set(bool(entry and entry.sensitive))
    try:
        result = await client.call_tool(name, arguments, raise_on_error=False)
        if result.is_error:
            # The tool's own message says what to change; classify it so the
            # model knows whether to fix the call, retry or stop.
            message = " ".join(
                block.text for block in result.content if hasattr(block, "text")
            )
            failure = from_tool_failure(name, message)
            record_tool_error(failure["error_kind"], failure["error_code"])
            return failure
        if result.data is not None:
            data = result.data
            return data if isinstance(data, dict) else {"result": data}
        return {
            "result": [block.text for block in result.content if hasattr(block, "text")]
        }
    except Exception as exc:  # noqa: BLE001 -- the model gets a typed, safe failure
        logger.exception("Builder MCP tool failed: {}", name)
        failure = from_tool_failure(name, str(exc))
        record_tool_error(failure["error_kind"], failure["error_code"])
        return failure
    finally:
        sensitive_tool_output.reset(sensitive)
        builder_mcp_operation.reset(token)


async def builder_turn(user, session_id: UUID, request: BuilderTurnRequest):
    row = await db_client.get_builder_conversation(
        str(session_id),
        organization_id=user.selected_organization_id,
        user_id=user.id,
    )
    scope = {
        "organization_id": user.selected_organization_id,
        "user_id": user.id,
    }
    # A message opens a trace. Answers, approvals and recoveries continue the
    # turn that message started, so one user turn is one trace.
    with builder_trace(
        user=user,
        session_id=session_id,
        operation="turn",
        input=request.model_dump(mode="json"),
        request_id=request.request_id,
        parent=None if request.message is not None else (row or {}).get("turn_trace"),
    ) as span:
        if request.message is not None and row is not None:
            await db_client.update_builder_conversation(
                row["id"], **scope, turn_trace=trace_parent(span)
            )
        async with aclosing(_builder_turn(user, session_id, request, row)) as events:
            async for event in events:
                record_turn_event(span, event)
                yield event


async def _turn_context(user, row: dict | None, request: BuilderTurnRequest) -> dict:
    """What the server knows that the browser must not supply: source and memory."""
    context: dict = {"current_workflow": None}
    if request.workflow_id is not None:
        workflow = await load_builder_workflow(
            user, UUID(row["id"]) if row else UUID(int=0), request.workflow_id
        )
        if request.message is not None:
            view = await project_workflow_to_sdk_view(workflow)
            revision = workflow_revision(workflow.workflow_definition)
            context["current_workflow"] = {
                "id": workflow.id,
                "code": view["code"],
                "revision": revision,
                # True while the saved agent is still what this conversation
                # last saved, so its own edits are not reported as changes.
                "unchanged": bool(row and row.get("end_revision") == revision),
            }
            memory = await db_client.get_builder_agent_memory(
                workflow.id, organization_id=user.selected_organization_id
            )
            if memory["updated_at"] is not None:
                context["memory"] = {
                    "notes": memory["notes"],
                    "checklist": memory["checklist"],
                }
    if request.message is not None and row is not None:
        summary, draft = await conversations.continuation_context(user, row)
        context["previous_summary"] = summary
        context["carried_code"] = draft
    return context


def _approval_resume(pending: dict, approval, kind: str, missing: str) -> dict:
    if (
        set(pending) != {approval.interrupt_id}
        or pending[approval.interrupt_id]["kind"] != kind
    ):
        raise HTTPException(409, missing)
    return {approval.interrupt_id: approval.model_dump(exclude={"interrupt_id"})}


async def _builder_turn(
    user, session_id: UUID, request: BuilderTurnRequest, row: dict | None = None
):
    """Relay tools automatically; pause for questions and approvals."""
    token = builder_mcp_user.set(user)
    try:
        context = await _turn_context(user, row, request)
        async with Client(mcp) as client:
            specs = [
                item.model_dump(mode="json", by_alias=True)
                for item in await client.list_tools()
                if item.name in BUILDER_TOOLS
            ]

            def operation(key: str) -> str:
                return f"{user.selected_organization_id}:{user.id}:{session_id}:{key}"

            async def pending_now() -> dict:
                previous = await local_step(user, session_id)
                return {item["id"]: item for item in previous["pending"]}

            if request.answers is not None or request.skip_questions:
                pending = await pending_now()
                questions = {
                    key for key, item in pending.items() if item["kind"] == "questions"
                }
                # Browser input may answer questions, never impersonate MCP results.
                if request.skip_questions:
                    if not questions:
                        raise HTTPException(422, "There are no questions to skip")
                    resume = {key: dict(SKIPPED) for key in questions}
                else:
                    if not request.answers or set(request.answers) - questions:
                        raise HTTPException(
                            422, "Only pending questions can be answered"
                        )
                    if set(request.answers) != questions:
                        raise HTTPException(422, "Answer all pending questions")
                    resume = dict(request.answers)
                for key, item in pending.items():
                    if item["kind"] == "mcp":
                        resume[key] = await call_builder_tool(
                            client,
                            item["tool_name"],
                            item["arguments"],
                            operation_id=operation(key),
                        )
            elif request.approval is not None:
                resume = _approval_resume(
                    await pending_now(),
                    request.approval,
                    "plan_approval",
                    "No matching requirements to review; reload and try again",
                )
            elif request.tool_approval is not None:
                # On approval the graph replays the tool past its approval
                # interrupt and asks for the write, which the loop below
                # runs. Nothing outside the draft changes before that.
                resume = _approval_resume(
                    await pending_now(),
                    request.tool_approval,
                    "approval",
                    "No matching change to review; reload and try again",
                )
            else:
                resume = None
            body = {
                "request_id": str(request.request_id),
                "checkpoint": request.checkpoint,
                "message": request.message,
                "resume": resume,
                "tools": specs,
                "capability": request.capability if request.message else None,
                **context,
            }
            yield {"type": "status", "message": "Thinking…"}
            for _ in range(30):
                async with aclosing(
                    _local_step_events(user, session_id, body)
                ) as events:
                    async for event in events:
                        if event["type"] == "session":
                            state = event["session"]
                        yield event
                pending = state["pending"]
                if not pending or any(item["kind"] != "mcp" for item in pending):
                    yield {"type": "done"}
                    return
                for item in pending:
                    yield {
                        "type": "status",
                        "message": _progress(item["tool_name"], item["arguments"]),
                    }
                outputs = await asyncio.gather(
                    *[
                        call_builder_tool(
                            client,
                            item["tool_name"],
                            item["arguments"],
                            operation_id=operation(item["id"]),
                        )
                        for item in pending
                    ]
                )
                results = {
                    item["id"]: output
                    for item, output in zip(pending, outputs, strict=True)
                }
                body = {
                    "request_id": str(uuid5(request.request_id, state["checkpoint"])),
                    "checkpoint": state["checkpoint"],
                    "resume": results,
                    "tools": specs,
                }
            yield {
                "type": "error",
                "message": "The builder reached its step limit. Resume to continue.",
            }
    except BuilderModelError as exc:
        yield exc.event()
    except HTTPException as exc:
        yield {
            "type": "error",
            "message": str(exc.detail),
            "status_code": exc.status_code,
        }
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Builder conversation failed")
        yield {
            "type": "error",
            "message": "The builder stopped unexpectedly. Resume to continue.",
        }
    finally:
        builder_mcp_user.reset(token)


async def save_builder_draft(
    user, session_id: UUID, checkpoint: str, workflow_id: int | None = None
) -> int:
    # The input workflow_id distinguishes edit (target id) from new (None);
    # it is reassigned below to the saved id, so capture intent first.
    is_edit = workflow_id is not None
    with builder_trace(
        user=user,
        session_id=session_id,
        operation="save",
        input={"checkpoint": checkpoint},
    ) as span:
        workflow_id = await _save_builder_draft(
            user, session_id, checkpoint, workflow_id
        )
        span.set_attribute("builder.outcome", "saved")
        span.set_attribute(
            "langfuse.observation.output", trace_json({"workflow_id": workflow_id})
        )
        # The one save boundary for both paths: edits via the builder worker and
        # new agents via POST /{session_id}/save. Best-effort -- analytics must
        # never change the result of a save.
        try:
            created_via, builder_edited = await db_client.get_workflow_origin(
                workflow_id, organization_id=user.selected_organization_id
            )
            await capture_tenant_event(
                distinct_id=str(user.provider_id),
                event=PostHogEvent.BUILDER_SAVED,
                organization_id=user.selected_organization_id,
                properties={
                    "session_id": str(session_id),
                    "workflow_id": workflow_id,
                    "is_edit": is_edit,
                    "workflow_origin": created_via,
                    "builder_edited": builder_edited,
                },
            )
        except Exception:  # noqa: BLE001 -- analytics is best-effort
            logger.warning("builder_saved analytics failed for session {}", session_id)
        return workflow_id


async def _save_builder_draft(
    user, session_id: UUID, checkpoint: str, workflow_id: int | None = None
) -> int:
    state = await load_session(user, session_id)
    if state.checkpoint != checkpoint or state.can_continue or not state.proposal:
        raise HTTPException(
            409, "Finish building and review the latest proposal before saving"
        )
    result = await preview_workflow_code(
        state.proposal.code, user.selected_organization_id, tidy=workflow_id is None
    )
    if not result["valid"]:
        raise HTTPException(
            422,
            result.get(
                "error", "Workflow validation failed; ask the builder to fix it"
            ),
        )
    if workflow_id is not None:
        workflow = await load_builder_workflow(user, session_id, workflow_id)
        if state.workflow_id != workflow_id or not state.workflow_revision:
            raise HTTPException(409, "Request a change before updating this workflow")
        definition = reconcile_positions(
            result["workflow"], workflow.workflow_definition
        )
        before = workflow.workflow_definition
        try:
            await db_client.save_workflow_draft(
                workflow_id,
                workflow_definition=definition,
                expected_workflow_revision=state.workflow_revision,
                workflow_name=result["name"] or None,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        await _record_save(
            user, session_id, workflow_id=workflow_id, before=before, after=definition
        )
        return workflow_id
    # One workflow per conversation. Existing UUID uniqueness makes retries atomic.
    try:
        workflow = await db_client.create_builder_workflow(
            workflow_uuid=str(
                uuid5(
                    NAMESPACE_URL,
                    f"dograh-builder:{user.selected_organization_id}:{user.id}:{session_id}",
                )
            ),
            name=result["name"],
            workflow_definition=result["workflow"],
            user_id=user.id,
            organization_id=user.selected_organization_id,
            builder_session_id=str(session_id),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    # From here the conversation belongs to the agent: it is listed in the
    # agent's history, and its notes and checklist are stored with the agent.
    await _record_save(
        user,
        session_id,
        workflow_id=workflow.id,
        before=None,
        after=workflow.workflow_definition,
        memory=state,
    )
    return workflow.id


async def _record_save(
    user, session_id, *, workflow_id: int, before, after, memory=None
) -> None:
    """Bookkeeping after an agent is saved. The save itself has already happened,
    so a failure here is logged and never turns a saved agent into an error."""
    try:
        await conversations.note_saved(
            user, session_id, workflow_id=workflow_id, before=before, after=after
        )
        if memory is not None:
            await db_client.save_builder_agent_memory(
                workflow_id,
                organization_id=user.selected_organization_id,
                notes=memory.notes.model_dump(),
                checklist=[
                    item.model_dump(exclude={"href"}) for item in memory.checklist
                ],
            )
    except Exception:  # noqa: BLE001 -- the agent is saved; history is secondary
        logger.exception(
            "Could not record builder save for conversation {}", session_id
        )


def encode_event(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"
