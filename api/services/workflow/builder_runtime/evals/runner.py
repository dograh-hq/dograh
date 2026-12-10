"""Run eval cases through the real loop: real model, real tools, a seeded organisation.

Each trial starts from a fresh agent (or none), sends the case's turns, and
answers cards the way the case says to. Every conversation starts with the
assistant, which hands it to the specialist whose job the request is; a turn
that taps a starting choice starts with that choice's specialist instead. A
case with ``"open": false`` creates its agent in the account without opening
it in the conversation. What the run left behind is graded by
``evals.grade``. This spends inference credits and writes to the organisation
it is pointed at, so it is opt-in and never part of the unit test suite.
"""

from contextlib import aclosing
from types import SimpleNamespace
from uuid import UUID, uuid4

from api.db import db_client
from api.schemas.workflow_builder import BuilderTurnRequest
from api.services.workflow.builder_validation import preview_workflow_code

from . import AGENTS, Outcome, grade

MAX_CARDS_PER_TURN = 8


def _answer(question: dict) -> list[str]:
    """A plausible answer: the first option offered, or a short free-text one."""
    if question.get("options"):
        return [question["options"][0]]
    return ["Use a sensible default."]


async def _run_turn(user, session_id: UUID, request: BuilderTurnRequest) -> dict:
    """One request through the same path the worker uses; returns the last session."""
    from api.services.workflow.builder import builder_turn
    from api.services.workflow.builder_runtime import conversations

    await conversations.for_turn(user, session_id, request)
    session = None
    async with aclosing(builder_turn(user, session_id, request)) as events:
        async for event in events:
            if event["type"] == "session":
                session = event["session"]
            elif event["type"] == "error":
                raise RuntimeError(event.get("message") or "The builder failed")
    if session is None:
        raise RuntimeError("The builder returned no session")
    # The worker stores the transcript, change counts and agent memory when a
    # run ends; do the same so a trial exercises that path too.
    await conversations.record_session(user, session_id, session)
    return session


def _agent_name(case: dict, trial: int) -> str:
    return f"[eval] {case['id']} #{trial}"


async def _create_agent(user, case: dict, trial: int) -> tuple[int, str]:
    """Create the case's agent and return its id and its source as a
    conversation reads it. That source is the saved agent projected back to
    SDK code, which is formatted differently from the fixture text, so a check
    that nothing changed has to compare against it."""
    from api.mcp_server.tools._workflow_projection import project_workflow_to_sdk_view

    code = AGENTS[case["agent"]]
    preview = await preview_workflow_code(
        code, user.selected_organization_id, tidy=True
    )
    if not preview.get("valid"):
        raise RuntimeError(f"Fixture agent {case['agent']} is not valid: {preview}")
    workflow = await db_client.create_builder_workflow(
        workflow_uuid=str(uuid4()),
        name=_agent_name(case, trial),
        workflow_definition=preview["workflow"],
        user_id=user.id,
        organization_id=user.selected_organization_id,
    )
    saved = await db_client.get_workflow(
        workflow.id, organization_id=user.selected_organization_id
    )
    return workflow.id, (await project_workflow_to_sdk_view(saved))["code"]


async def run_trial(user, case: dict, trial: int = 1, *, keep: bool = False) -> dict:
    from api.services.workflow.builder import save_builder_draft
    from api.services.workflow.builder_runtime import conversations
    from api.services.workflow.builder_runtime.service import stored_channel_values
    from api.services.workflow.builder_runtime.working_copy import source_revision

    outcome = Outcome()
    # The agent the conversation is open on, and the one to archive afterwards.
    workflow_id = None
    created_id = None
    start_code = ""
    session_id = None
    opened = bool(case.get("agent")) and case.get("open", True)
    try:
        if case.get("agent"):
            created_id, start_code = await _create_agent(user, case, trial)
        if opened:
            workflow_id = created_id
            row = await conversations.open_for_workflow(user, workflow_id)
            session_id = UUID(row["id"])
        else:
            session_id = uuid4()
        approvals = case.get("approvals", "approve")
        session: dict = {"checkpoint": None}
        stopped = False
        for turn in case["turns"]:
            if stopped:
                break
            session = await _run_turn(
                user,
                session_id,
                BuilderTurnRequest(
                    request_id=uuid4(),
                    workflow_id=workflow_id,
                    checkpoint=session.get("checkpoint"),
                    message=turn["message"].replace(
                        "{agent_name}", _agent_name(case, trial)
                    ),
                    capability=turn.get("capability"),
                ),
            )
            # A turn's receipts grow as its cards are answered, so the last
            # session of the turn holds all of them, once.
            turn_receipts = session.get("receipts") or []
            for _ in range(MAX_CARDS_PER_TURN):
                pending = [p for p in session["pending"] if p["kind"] != "mcp"]
                if not pending:
                    break
                card = pending[0]
                base = {
                    "request_id": uuid4(),
                    "workflow_id": workflow_id,
                    "checkpoint": session["checkpoint"],
                }
                if card["kind"] == "questions":
                    outcome.question_cards += 1
                    if case.get("questions", "answer") == "skip":
                        request = BuilderTurnRequest(**base, skip_questions=True)
                    else:
                        request = BuilderTurnRequest(
                            **base,
                            answers={
                                item["id"]: {
                                    q["id"]: _answer(q) for q in item["questions"]
                                }
                                for item in pending
                                if item["kind"] == "questions"
                            },
                        )
                elif card["kind"] == "plan_approval":
                    if approvals == "stop":
                        stopped = True
                        break
                    request = BuilderTurnRequest(
                        **base,
                        approval={
                            "interrupt_id": card["id"],
                            "brief_revision": card["brief_revision"],
                            "decision": "approve",
                        },
                    )
                else:
                    outcome.approvals.append(card)
                    if approvals == "stop":
                        stopped = True
                        break
                    request = BuilderTurnRequest(
                        **base,
                        tool_approval={
                            "interrupt_id": card["id"],
                            "decision": "approve" if approvals == "approve" else "deny",
                            "feedback": ""
                            if approvals == "approve"
                            else "No, leave it as it is.",
                        },
                    )
                session = await _run_turn(user, session_id, request)
                turn_receipts = session.get("receipts") or []
            else:
                if any(p["kind"] != "mcp" for p in session["pending"]):
                    # Still asking after every card was answered: a loop, not
                    # a result to grade.
                    outcome.error = (
                        f"Cards were still pending after {MAX_CARDS_PER_TURN} "
                        "answers in one turn"
                    )
                    stopped = True
            outcome.receipts.extend(turn_receipts)
            # The worker saves a finished edit to the agent's draft; do the same
            # so later turns see what a real conversation would.
            if (
                workflow_id
                and session.get("proposal")
                and not session["pending"]
                and not session.get("can_continue")
            ):
                await save_builder_draft(
                    user, session_id, session["checkpoint"], workflow_id
                )
        values = (
            await stored_channel_values(
                session_id, user.selected_organization_id, user.id
            )
            or {}
        )
        outcome.start_code = start_code if opened else ""
        outcome.code = values.get("working_code") or outcome.start_code
        outcome.transcript = session.get("messages") or []
        outcome.pending = [
            p for p in session.get("pending") or [] if p["kind"] != "mcp"
        ]
        outcome.loaded_packs = values.get("loaded_packs") or []
        outcome.holder = values.get("holder")
        outcome.mode = values.get("mode")
        outcome.notes = values.get("notes") or {}
        outcome.tool_calls = [
            call["name"]
            for message in values.get("agent_messages") or []
            for call in getattr(message, "tool_calls", None) or []
        ]
        validated = values.get("validated_working_copy") or {}
        outcome.validated = bool(outcome.code) and validated.get(
            "revision"
        ) == source_revision(outcome.code)
    except Exception as exc:  # noqa: BLE001 -- a failed run is a failed trial, not a crash
        outcome.error = f"{type(exc).__name__}: {exc}"
    finally:
        if not keep:
            # Leave nothing behind in the organisation's history or agent list.
            try:
                if session_id is not None:
                    await conversations.delete(user, session_id)
            except Exception:  # noqa: BLE001 -- cleanup is best-effort
                pass
            try:
                if created_id:
                    await db_client.update_workflow_status(
                        created_id, "archived", user.selected_organization_id
                    )
            except Exception:  # noqa: BLE001 -- cleanup is best-effort
                pass
    result = grade(case, outcome)
    result.update(
        trial=trial,
        conversation_id=str(session_id) if session_id else None,
        holder=outcome.holder,
        handovers=outcome.handovers,
        mode=outcome.mode,
        question_cards=outcome.question_cards,
        tool_calls=outcome.tool_calls,
        loaded_packs=outcome.loaded_packs,
        reply=outcome.replies[-1].get("content") if outcome.replies else None,
        receipt=outcome.replies[-1].get("receipt") if outcome.replies else None,
        pending=[
            {"kind": p["kind"], "action": p.get("action")} for p in outcome.pending
        ],
    )
    return result


async def eval_user(organization_id: int, user_id: int):
    user = await db_client.get_user_by_id(user_id)
    if user is None or not await db_client.is_user_member_of_organization(
        user_id, organization_id
    ):
        raise ValueError("The user must belong to the selected organization")
    return SimpleNamespace(
        id=user.id,
        provider_id=user.provider_id,
        selected_organization_id=organization_id,
    )
