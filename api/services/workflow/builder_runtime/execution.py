"""Durable builder execution. HTTP clients admit work and subscribe to its events."""

import asyncio
from contextlib import aclosing
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5

from fastapi import HTTPException
from loguru import logger

from api.db import db_client
from api.db.workflow_builder import BuilderBusy
from api.enums import PostHogEvent
from api.schemas.workflow_builder import BuilderSession, BuilderTurnRequest
from api.services.posthog_tenant import capture_tenant_event

from . import conversations
from .model import builder_service_key

ACTIVE = {"queued", "running"}


def _scope(user, session_id) -> dict:
    return {
        "organization_id": user.selected_organization_id,
        "user_id": user.id,
        "session_id": str(session_id),
    }


async def enqueue_builder_run(run_id: str) -> None:
    from api.tasks.arq import enqueue_job
    from api.tasks.function_names import FunctionNames

    # The database owns admission and exclusion. A fresh wake is safe even if an
    # ARQ result from an interrupted earlier attempt is still retained in Redis.
    await enqueue_job(
        FunctionNames.PROCESS_BUILDER_RUN, run_id, _job_id=f"builder:{run_id}:{uuid4()}"
    )


async def admit_builder_turn(
    user, session_id: UUID, request: BuilderTurnRequest
) -> dict:
    if not user.selected_organization_id:
        raise HTTPException(403, "Select an organization first")
    # Refuse before anything is stored: without a Dograh key the run could only fail.
    await builder_service_key(user.selected_organization_id)
    replayed = await db_client.get_builder_run(
        str(request.request_id), **_scope(user, session_id)
    )
    row = None
    if replayed is None:
        # A retried admission must not be refused because its first attempt
        # already moved the conversation on.
        row = await conversations.for_turn(user, session_id, request, touch=False)
    try:
        run = await db_client.admit_builder_run(
            **_scope(user, session_id),
            request=request.model_dump(mode="json"),
            # A conversation deleted since the check above takes no more turns.
            require_conversation=True,
        )
    except BuilderBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if row is not None:
        # Only an admitted turn counts: a refused one leaves the title, the
        # idle timer and the funnel as they were.
        first_message = request.message is not None and not row["title"]
        await conversations.touch_for_turn(user, row, request)
        if first_message:
            try:
                await capture_tenant_event(
                    distinct_id=str(user.provider_id),
                    event=PostHogEvent.BUILDER_CONVERSATION_STARTED,
                    organization_id=user.selected_organization_id,
                    properties={
                        "session_id": str(session_id),
                        "workflow_id": request.workflow_id,
                    },
                )
            except Exception:  # noqa: BLE001 -- analytics is best-effort
                logger.warning("Builder conversation analytics failed")
    if run["status"] in ACTIVE:
        try:
            await enqueue_builder_run(run["id"])
        except Exception:  # noqa: BLE001 -- persist a safe error at the worker/queue boundary
            # The periodic sweep recovers a committed admission after a Redis outage.
            logger.exception(
                "Builder request {} is durable but could not be queued", run["id"]
            )
    return run


async def get_run(user, session_id: UUID, run_id: UUID | str) -> dict:
    run = await db_client.get_builder_run(str(run_id), **_scope(user, session_id))
    if run is None:
        raise HTTPException(404, "Builder run not found")
    return run


async def stream_builder_run(user, session_id: UUID, run_id: str, after: int = 0):
    from api.services.workflow.builder import encode_event

    run = await get_run(user, session_id, run_id)
    yield encode_event({"type": "run", "run_id": run_id})
    if run["status"] == "queued":
        yield encode_event(
            {
                "type": "status",
                "message": "Your request is queued. Waiting for the builder to start…",
            }
        )
    quiet = 0
    while True:
        rows = await db_client.builder_run_events(
            run_id, **_scope(user, session_id), after=after
        )
        for row in rows:
            after = row["seq"]
            yield f"id: {after}\n" + encode_event({**row["event"], "seq": after})
        if rows:
            quiet = 0
            continue
        run = await get_run(user, session_id, run_id)
        if run["status"] not in ACTIVE:
            # Re-read after observing terminal status: the final event and status
            # commit together, but may have committed after the previous query.
            final = await db_client.builder_run_events(
                run_id, **_scope(user, session_id), after=after
            )
            for row in final:
                after = row["seq"]
                yield f"id: {after}\n" + encode_event({**row["event"], "seq": after})
            if final:
                continue
            return
        await asyncio.sleep(0.5)
        quiet += 1
        if quiet % 30 == 0:
            if run["status"] == "queued":
                yield encode_event(
                    {
                        "type": "status",
                        "message": "Your request is saved and still waiting for the builder to start. You can wait or stop it.",
                    }
                )
            else:
                yield ": heartbeat\n\n"


async def session_with_execution(
    user, session_id: UUID, session: BuilderSession | None = None
) -> BuilderSession:
    from api.services.workflow.builder import conversation_session

    run = await db_client.latest_builder_run(**_scope(user, session_id))
    row = await db_client.get_builder_conversation(
        str(session_id),
        organization_id=user.selected_organization_id,
        user_id=user.id,
    )
    if row is None:
        raise HTTPException(404, "Builder session not found")
    session = session or await conversation_session(
        user, row, active=bool(run and run["status"] in ACTIVE)
    )
    if run:
        session.active_run_id = UUID(run["id"]) if run["status"] in ACTIVE else None
        session.run_status = run["status"]
    return session


async def cancel_run(user, session_id: UUID, run_id: UUID) -> dict:
    await get_run(user, session_id, run_id)
    requested = await db_client.cancel_builder_run(
        str(run_id), **_scope(user, session_id)
    )
    return {"cancel_requested": requested}


async def execute_builder_run(run_id: str) -> None:
    """ARQ entry: identity and work come from admitted data, never job arguments."""
    from api.services.workflow.builder import (
        builder_turn,
        conversation_session,
        load_session,
        save_builder_draft,
    )

    async with db_client.claim_builder_run(run_id) as run:
        if run is None:
            return
        if run["attempts"] > 3:
            await db_client.append_builder_event(
                run_id,
                {
                    "type": "error",
                    "message": "Recovery stopped after three attempts. Reopen the conversation to continue.",
                },
                status="failed",
            )
            return

        user = await db_client.get_user_by_id(run["user_id"])
        if user is None or not await db_client.is_user_member_of_organization(
            run["user_id"], run["organization_id"]
        ):
            await db_client.append_builder_event(
                run_id,
                {
                    "type": "error",
                    "message": "Organisation access is no longer available.",
                },
                status="failed",
            )
            return
        actor = SimpleNamespace(
            id=user.id,
            provider_id=user.provider_id,
            selected_organization_id=run["organization_id"],
        )
        session_id = UUID(run["session_id"])
        request = BuilderTurnRequest.model_validate(run["request"])

        async def track(event: str, **properties) -> None:
            # Builder lifecycle analytics. Telemetry must never fail a run, so
            # swallow everything; the funnel tolerates an occasional miss.
            try:
                await capture_tenant_event(
                    distinct_id=str(actor.provider_id),
                    event=event,
                    organization_id=actor.selected_organization_id,
                    properties={"session_id": str(session_id), **properties},
                )
            except Exception:  # noqa: BLE001 -- analytics is best-effort
                logger.warning(
                    "Builder analytics event {} failed for run {}", event, run_id
                )

        async def publish(session: BuilderSession) -> None:
            """Store the transcript, then send the session with its conversation."""
            await conversations.record_session(
                actor, session_id, session.model_dump(mode="json")
            )
            row = await db_client.get_builder_conversation(
                str(session_id),
                organization_id=actor.selected_organization_id,
                user_id=actor.id,
            )
            if row is not None:
                session = await conversation_session(actor, row, session=session)
            await db_client.append_builder_event(
                run_id, {"type": "session", "session": session.model_dump(mode="json")}
            )

        async def failed(event):
            # A failed inference may still have checkpointed the user input or
            # completed tools. Send that checkpoint before the terminal error.
            try:
                session = await load_session(actor, session_id)
            except Exception:  # noqa: BLE001 -- preserve the original failure if checkpoint storage is unavailable
                logger.warning("Could not refresh failed builder run {}", run_id)
            else:
                await publish(session)
            await db_client.append_builder_event(run_id, event, status="failed")
            await track(
                PostHogEvent.BUILDER_ERROR,
                message=str(event.get("message", ""))[:300],
                status_code=event.get("status_code"),
                is_edit=request.workflow_id is not None,
            )

        async def stopped():
            try:
                session = await load_session(actor, session_id)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                if request.message is not None:
                    # Stopped before the first checkpoint: the request is all
                    # there is, and history must still show it.
                    await conversations.record_session(
                        actor,
                        session_id,
                        {
                            "messages": [
                                {
                                    "id": str(request.request_id),
                                    "role": "user",
                                    "content": request.message,
                                }
                            ]
                        },
                    )
            else:
                await publish(session)
            await db_client.append_builder_event(
                run_id,
                {
                    "type": "cancelled",
                    "message": "Stopped. Your working copy is preserved.",
                },
                status="cancelled",
            )

        if run["cancel_requested"]:
            await stopped()
            return

        async def work():
            current = None
            if run["attempts"] > 1:
                try:
                    current = await load_session(actor, session_id)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                if current is not None and current.checkpoint != request.checkpoint:
                    # An admitted request already advanced the graph. Continue its
                    # durable state instead of appending the original message twice.
                    if current.pending and any(
                        p.kind != "mcp" for p in current.pending
                    ):
                        await publish(current)
                        await db_client.append_builder_event(
                            run_id, {"type": "done"}, status="completed"
                        )
                        return
                    if not current.can_continue:
                        await finish(current)
                        return
                    resumed = BuilderTurnRequest(
                        request_id=uuid5(UUID(run_id), current.checkpoint),
                        checkpoint=current.checkpoint,
                        workflow_id=request.workflow_id,
                    )
                else:
                    resumed = request
            else:
                resumed = request
            latest = current
            async with aclosing(builder_turn(actor, session_id, resumed)) as events:
                async for event in events:
                    if event["type"] == "session":
                        latest = BuilderSession.model_validate(event["session"])
                    if event["type"] == "done":
                        if latest is not None:
                            await finish(latest)
                        else:
                            await db_client.append_builder_event(
                                run_id, event, status="completed"
                            )
                        continue
                    if event["type"] == "error":
                        await failed(event)
                        continue
                    await db_client.append_builder_event(run_id, event)

        async def finish(session: BuilderSession):
            is_edit = request.workflow_id is not None
            saved_draft = False
            if (
                is_edit
                and session.proposal
                and not session.can_continue
                and not session.pending
            ):
                await db_client.append_builder_event(
                    run_id, {"type": "status", "message": "Updating your agent…"}
                )
                saved = await save_builder_draft(
                    actor, session_id, session.checkpoint, request.workflow_id
                )
                await db_client.append_builder_event(
                    run_id, {"type": "saved", "workflow_id": saved}
                )
                saved_draft = True
                # builder_saved is emitted inside save_builder_draft (the one
                # save boundary shared with the new-agent POST /save path).
            # A valid proposal means a working agent now exists (new agents are
            # already persisted as V1; edits are saved just above).
            if session.proposal:
                await track(
                    PostHogEvent.BUILDER_AGENT_BUILT,
                    is_edit=is_edit,
                    workflow_id=request.workflow_id,
                    saved_draft=saved_draft,
                )
            if not session.can_continue and not session.pending:
                # The turn is over: report what it could not do and what the
                # user turned down, so gaps are measured and not guessed.
                for item in session.receipts:
                    if item.get("kind") == "unsupported_request":
                        await track(
                            PostHogEvent.BUILDER_UNSUPPORTED_REQUEST,
                            category=item.get("category"),
                            is_edit=is_edit,
                        )
                    elif item.get("kind") == "rejected":
                        await track(
                            PostHogEvent.BUILDER_APPROVAL_REJECTED,
                            action=item.get("action"),
                        )
                    elif item.get("kind") == "pack_loaded":
                        await track(
                            PostHogEvent.BUILDER_PACK_LOADED,
                            pack=item.get("pack"),
                            implicit=bool(item.get("implicit")),
                        )
            await publish(session)
            await db_client.append_builder_event(
                run_id, {"type": "done"}, status="completed"
            )

        task = asyncio.create_task(work())
        try:
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=1)
                if done:
                    break
                if await db_client.heartbeat_builder_run(run_id):
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    await stopped()
                    return
            await task
        except asyncio.CancelledError:
            # Worker shutdown preserves the active row for recovery; user Stop is
            # handled above. Cancellation never implies the request was completed.
            raise
        except HTTPException as exc:
            await failed(
                {
                    "type": "error",
                    "message": str(exc.detail),
                    "status_code": exc.status_code,
                },
            )
        except Exception:  # noqa: BLE001 -- persist a safe error at the worker/queue boundary
            logger.exception("Builder run {} failed", run_id)
            await failed(
                {
                    "type": "error",
                    "message": "The builder stopped unexpectedly. Reopen the conversation to continue.",
                },
            )
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
