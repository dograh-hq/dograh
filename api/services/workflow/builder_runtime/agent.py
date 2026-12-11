"""One model and tool loop, shared by the Dograh assistant and its specialists.

A conversation is held by one specialist at a time. The assistant holds every
new one: it answers questions about Dograh and the account and hands anything
else to the specialist whose job it is (the builder, calls, telephony, voice,
integrations, knowledge). Each has its own system prompt and its own tools on
top of the ones all share. ``hand_over`` gives the conversation to another
one, which sees everything said so far and keeps it until the work moves on.
What a specialist is and has is data in ``registry``; nothing here names one
except the builder, whose planning and writing this loop gates.

``holder`` says who has the conversation. ``mode`` says what may be written:
``assist`` (anyone but the builder: only what is outside an agent's source, and
only with an agent open), ``plan`` (the builder, with no agent to write to
until a brief is approved) and ``build`` (the builder, with a draft to edit).
What may be written is policy, not graph shape: a call that cannot run is
answered with a reason. The model has a private message channel; the public
transcript holds only what the user sees.
"""

import json
import re
from copy import deepcopy
from typing import Annotated, Any, Literal
from uuid import uuid4

from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import InjectedToolCallId, StructuredTool, tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import InjectedState, ToolNode
from langgraph.types import Command, Send, interrupt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from typing_extensions import TypedDict

from api.schemas.tool import CreateToolRequest, UpdateToolRequest
from api.services.voice_prompting_guide import render_guide
from api.services.workflow.authoring.contracts import CallBrief

from .context import (
    capture_tool_results,
    compact,
    fence_untrusted,
    merge_tool_results,
    model_history,
)
from .progress import report_progress
from .prompt import (
    NOTE_SECTIONS,
    NOTES_CHARACTERS,
    approved_brief_message,
    notes_from_brief,
    notes_size,
    system_prompt,
    toolkit_howto,
)
from .receipts import add_receipt, bump, status_line
from .registry import (
    ASSISTANT,
    BUILDER,
    DOCS_URL,
    HARNESS_VERSION,
    SPECIALISTS,
    SUPPORT_URL,
    always_loaded,
    available_specialists,
    available_toolkits,
    feature_enabled,
    owner_of,
    pack_of,
    pack_tools,
    specialist,
    specialist_index,
    tool_available,
    tool_entry,
    toolkit_index,
    toolkits_of,
)
from .schemas import (
    BuilderQuestion,
    QuestionBatch,
    validate_answers,
    validate_plan_decision,
    validate_tool_decision,
)
from .tool_errors import blocked, not_loaded, tool_error, unknown_tool
from .tool_schemas import tool_request_schema
from .working_copy import SourceEdit, patch_source, read_source, source_revision

MAX_VALIDATION_ATTEMPTS = 3
MAX_CHECKLIST_ITEMS = 30
# One question card before the brief; the rest becomes assumptions.
PLAN_QUESTION_CARDS = 1
# A request that keeps being passed on is answered by whoever has it.
MAX_HANDOVERS_PER_TURN = 3
MESSAGES = "agent_messages"

_SECRET = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|Bearer\s+[A-Za-z0-9._\-]{20,}|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9\-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


def _keep_latest(_current, new):
    # A tool that interrupts twice in one turn (approval, then the relay) makes
    # run_step write last_request_id on both resumes within one superstep. Take
    # the latest rather than erroring on the concurrent write.
    return new


class BuilderState(TypedDict, total=False):
    harness_version: int
    conversation_id: str
    workflow_id: int | None
    workflow_revision: str | None
    # What the user sees.
    messages: Annotated[list[AnyMessage], add_messages]
    # What the model sees: the opening, then appended turns and tool exchanges.
    agent_messages: Annotated[list[AnyMessage], add_messages]
    history_cut: int
    # Who has the conversation: a specialist's name from the registry.
    holder: str
    mode: Literal["assist", "plan", "build"]
    phase: Literal["active", "complete"]
    brief: dict[str, Any] | None
    brief_revision: int
    approved_brief_revision: int | None
    question_cards: int
    candidate_revision: int
    # The source when this turn began, to tell whether the turn changed it.
    previous_code: str | None
    working_code: str | None
    edit_history: list[str]
    validated_working_copy: dict | None
    proposal: dict[str, Any] | None
    # The user approved replacing the saved agent in this turn.
    replace_approved: bool
    loaded_packs: list[str]
    notes: dict[str, str]
    checklist: list[dict]
    # The notes and checklist as this turn found them. Only what differs from
    # it is written back, so a teammate's edit made meanwhile is kept.
    memory_base: dict
    # What ran in this turn; the status line is built from it.
    receipts: list[dict]
    # Totals for the whole conversation, shown in the history list.
    changes: dict[str, int]
    tool_results: Annotated[dict[str, dict], merge_tool_results]
    validation_attempts: int
    model_repair_attempts: int
    idle_turns: int
    pending_tool_calls: Annotated[list[dict], _keep_latest]
    tools: Annotated[list[dict], _keep_latest]
    last_request_id: Annotated[str, _keep_latest]


class SetupItem(BaseModel):
    """A connection, piece of data or setting the agent still needs."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=300)
    kind: Literal[
        "tool", "credential", "knowledge", "telephony", "voice_model", "data", "other"
    ] = "other"

    @model_validator(mode="before")
    @classmethod
    def from_text(cls, value):
        return {"text": value} if isinstance(value, str) else value


def _result(call_id: str, payload: dict, *, error: bool = False, **updates) -> Command:
    return Command(
        update={
            MESSAGES: [
                ToolMessage(
                    content=json.dumps(payload),
                    tool_call_id=call_id,
                    status="error"
                    if error or (isinstance(payload, dict) and payload.get("error"))
                    else "success",
                )
            ],
            **updates,
        }
    )


def _working_source(state: dict) -> str:
    return (
        state["working_code"]
        if state.get("working_code") is not None
        else state.get("previous_code") or ""
    )


def holder(state: dict) -> str:
    """Which specialist has the conversation."""
    if specialist(state.get("holder")) is not None:
        return state["holder"]
    return ASSISTANT if state.get("mode", "assist") == "assist" else BUILDER


def has_agent(state: dict) -> bool:
    """An agent is open in the conversation: a saved one or an unsaved draft."""
    return bool(state.get("workflow_id") or _working_source(state))


def can_write(state: dict) -> bool:
    """There is an agent to change: one is open, or a brief was approved."""
    if holder(state) != BUILDER:
        return has_agent(state)
    return state.get("mode") == "build"


def loaded_packs(state: dict) -> list[str]:
    """The packs whoever has the conversation works with: its own, and the
    toolkits it loaded. A toolkit another specialist loaded is not carried."""
    who = holder(state)
    names = always_loaded(who)
    for name in state.get("loaded_packs") or []:
        if name not in names and name in toolkits_of(who):
            names.append(name)
    return names


def reconcile_checklist(
    current: list[dict] | None, gaps: list[SetupItem] | None
) -> tuple[list[dict], dict]:
    """Supplied gaps are what is still open; an open item left out is resolved."""
    current = list(current or [])
    if gaps is None:
        return current, {}

    def key(text: str) -> str:
        return " ".join(text.lower().split())

    wanted = {key(gap.text): gap for gap in gaps}
    result = []
    added = resolved = 0
    seen = set()
    for item in current:
        name = key(item["text"])
        seen.add(name)
        if name in wanted:
            if item.get("status") != "open":
                added += 1
            result.append({**item, "status": "open", "kind": wanted[name].kind})
        else:
            if item.get("status") == "open":
                resolved += 1
            result.append({**item, "status": "done"})
    for name, gap in wanted.items():
        if name not in seen:
            added += 1
            result.append(
                {
                    "id": uuid4().hex[:12],
                    "text": gap.text,
                    "kind": gap.kind,
                    "status": "open",
                }
            )
    # Keep every open item; drop the oldest resolved ones beyond the cap.
    while len(result) > MAX_CHECKLIST_ITEMS:
        index = next(
            (i for i, item in enumerate(result) if item["status"] != "open"), None
        )
        if index is None:
            break
        result.pop(index)
    opened = sum(1 for item in result if item["status"] == "open")
    return result, {"added": added, "resolved": resolved, "open": opened}


# --------------------------------------------------------------------------
# Core tools
# --------------------------------------------------------------------------


@tool
def ask_questions(
    questions: Annotated[list[BuilderQuestion], Field(min_length=1, max_length=3)],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Ask up to three missing details using an interactive card the user can skip.

    Use single for one choice, multiple for several values, text for free text.
    Before an agent exists you get one card. Never ask again about something
    the user already supplied.
    """
    planning = not can_write(state)
    asked = state.get("question_cards", 0)
    if planning and asked >= PLAN_QUESTION_CARDS:
        return _result(
            tool_call_id,
            blocked(
                "You already asked one round of questions. Go on with what you "
                "know. If you are planning an agent, submit the brief with "
                "submit_brief and list what is still unknown as assumptions. "
                "Otherwise answer and say what you assumed."
            ),
        )
    payload = QuestionBatch(questions=questions).model_dump()
    answers = interrupt({"kind": "questions", "skippable": True, **payload})
    validated = validate_answers(payload["questions"], answers)
    if validated.get("skipped"):
        content = {
            "skipped": True,
            "instruction": (
                "The user chose to continue without answering. Do not ask again. "
                + (
                    "If you are planning an agent, submit the brief and list each "
                    "unanswered point as an assumption. Otherwise use your best "
                    "judgement and say what you assumed."
                    if planning
                    else "Use your best judgement and say what you assumed."
                )
            ),
        }
    else:
        content = validated
    message = ToolMessage(content=json.dumps(content), tool_call_id=tool_call_id)
    return Command(
        update={
            MESSAGES: [message],
            "messages": [message],
            "question_cards": asked + 1,
        }
    )


@tool
def submit_brief(
    brief: CallBrief,
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Show the complete business requirements for approval before building.

    Only when the user asked for a new agent and none is open. Sort each
    requested action into built_now, needs_setup or not_supported. The user
    approves or asks for changes on the card. Never assume approval from chat.
    Call this on its own.
    """
    if can_write(state):
        return _result(
            tool_call_id,
            blocked(
                "An agent already exists in this conversation, so there is no "
                "brief to approve. Change it with patch_workflow. If the user "
                "wants a different agent, ask whether to replace this one or "
                "create a new agent from the Agents page."
            ),
        )
    revision = state.get("brief_revision", 0) + 1
    # Interrupt before any handoff. On resume LangGraph replays this tool with
    # the checkpointed arguments, so approval is bound to this exact brief.
    decision = validate_plan_decision(
        revision,
        interrupt(
            {
                "kind": "plan_approval",
                "brief": brief.model_dump(),
                "brief_revision": revision,
            }
        ),
    )
    if decision.decision == "revise":
        return _result(
            tool_call_id,
            {
                "approved": False,
                "brief_revision": revision,
                "feedback": decision.feedback,
            },
            # Planning has started: a brief is with the user.
            mode="plan",
            brief=brief.model_dump(),
            brief_revision=revision,
            approved_brief_revision=None,
            messages=[
                HumanMessage(
                    content=f"Changes requested to requirements {revision}: {decision.feedback}"
                )
            ],
        )
    data = brief.model_dump()
    return Command(
        update={
            MESSAGES: [
                ToolMessage(
                    content=json.dumps({"approved": True, "brief_revision": revision}),
                    tool_call_id=tool_call_id,
                ),
                # Sent once: the brief and the voice guide the draft is written from.
                HumanMessage(
                    content=approved_brief_message(data, revision, render_guide())
                ),
            ],
            "mode": "build",
            "brief": data,
            "brief_revision": revision,
            "approved_brief_revision": revision,
            "validation_attempts": 0,
            "notes": notes_from_brief(data),
            "messages": [
                HumanMessage(
                    content=f"Approved requirements {revision}. Build the agent."
                )
            ],
        }
    )


_TARGETS = tuple(item.name for item in SPECIALISTS if item.name != ASSISTANT)


@tool
def hand_over(
    to: Literal[_TARGETS],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Give this conversation to the specialist whose job the user's request is.

    Use a name listed under "Handing over" in your instructions. That
    specialist reads the whole conversation and keeps it from then on, so call
    this on its own and do not reply first. Never for a question about Dograh
    or about the account, which you answer yourself.
    """
    names = {spec["name"] for spec in state.get("tools") or []}
    current = holder(state)
    if to == current:
        return _result(tool_call_id, blocked(_ALREADY_YOURS))
    if specialist(to) not in available_specialists(names):
        return _result(
            tool_call_id,
            tool_error(
                f"There is no specialist named `{to}` here.",
                code="unknown_specialist",
                specialists=specialist_index(current, names),
            ),
        )
    receipts = state.get("receipts", [])
    if sum(item["kind"] == "handover" for item in receipts) >= MAX_HANDOVERS_PER_TURN:
        return _result(tool_call_id, blocked(_HANDED_OVER_ENOUGH))
    code = _working_source(state)
    checked = (state.get("validated_working_copy") or {}).get("revision")
    if code != (state.get("previous_code") or "") and checked != source_revision(code):
        # Only the builder can check a draft, so it is not passed on unchecked.
        return _result(tool_call_id, blocked(_CHECK_THE_DRAFT_FIRST))
    updates: dict[str, Any] = {"mode": "assist"}
    if to == BUILDER:
        # The builder plans until there is an agent to write to, and gets its
        # own question card for planning.
        started = has_agent(state) or state.get("approved_brief_revision") is not None
        updates = {"mode": "build" if started else "plan", "question_cards": 0}
    return _result(
        tool_call_id,
        {
            "handed_over": True,
            "to": to,
            "instruction": (
                f"The {to} specialist has this conversation now, and you are "
                "that specialist. Follow your instructions and act on the "
                "user's last request."
            ),
        },
        holder=to,
        receipts=add_receipt(state, "handover", to=to, by=current),
        **updates,
    )


@tool
def load_toolkit(
    name: str,
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Load one of your toolkits and learn how to use it.

    Its tools are available from your next step and stay for the whole
    conversation. Load only what the current request needs.
    """
    names = {spec["name"] for spec in state.get("tools") or []}
    who = holder(state)
    if name not in {found.name for found in available_toolkits(who, names)}:
        return _result(
            tool_call_id,
            tool_error(
                f"You have no toolkit named `{name}`.",
                code="unknown_toolkit",
                toolkits=toolkit_index(who, names),
            ),
        )
    tools = [entry.name for entry in pack_tools(name, names)]
    if name in loaded_packs(state):
        return _result(
            tool_call_id,
            {"loaded": name, "already_loaded": True, "tools": tools},
        )
    return _result(
        tool_call_id,
        {"loaded": name, "tools": tools, "how_to": toolkit_howto(name, who)},
        loaded_packs=[*(state.get("loaded_packs") or []), name],
        receipts=add_receipt(state, "pack_loaded", pack=name),
    )


@tool
def update_agent_notes(
    section: Literal["purpose", "decisions", "findings"],
    content: Annotated[str, Field(max_length=NOTES_CHARACTERS)],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Replace one section of the open agent's durable notes.

    Notes are loaded into every future conversation about this agent and the
    user can read and edit them. Record lasting decisions, constraints and test
    findings. Keep earlier points that still hold. Never store secrets.
    """
    if _SECRET.search(content):
        return _result(
            tool_call_id,
            tool_error(
                "This looks like it contains a key or token. Notes must not hold "
                "secrets. Remove it and tell the user to add it as a credential.",
                code="secret_in_notes",
            ),
        )
    notes = {**(state.get("notes") or {}), section: content.strip()}
    size = notes_size(notes)
    if size > NOTES_CHARACTERS:
        return _result(
            tool_call_id,
            tool_error(
                f"Notes are capped at {NOTES_CHARACTERS:,} characters in total and "
                f"this would make {size:,}. Shorten this section or another one.",
                code="notes_too_long",
                sections={key: len(str(notes.get(key) or "")) for key in NOTE_SECTIONS},
            ),
        )
    return _result(
        tool_call_id,
        {"saved": True, "characters": size, "limit": NOTES_CHARACTERS},
        notes=notes,
    )


@tool
async def read_past_conversation(
    state: Annotated[dict, InjectedState],
    conversation_id: str | None = None,
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=12000)] = 8000,
) -> dict:
    """Read the user's earlier conversations with you about the open agent.

    With no agent open, it covers conversations that had none. Without an ID,
    lists the titles and summaries of the last ten. With an ID,
    returns a page of that conversation's transcript. Use only when the user
    refers to earlier work; nothing from past conversations is in context.
    """
    from .conversations import past_conversation_page, past_conversations

    if conversation_id is None:
        return await past_conversations(
            workflow_id=state.get("workflow_id"),
            current_id=state.get("conversation_id"),
        )
    return await past_conversation_page(
        conversation_id,
        workflow_id=state.get("workflow_id"),
        offset=offset,
        limit=limit,
    )


@tool
def read_tool_result(
    result_id: str,
    state: Annotated[dict, InjectedState],
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=12000)] = 8000,
) -> dict:
    """Read a page of a stored tool result that was too large to show in full."""
    result = state.get("tool_results", {}).get(result_id)
    if result is None:
        return tool_error("Unknown result ID.", code="unknown_result")
    content = result["content"]
    end = min(offset + limit, len(content))
    page = content[offset:end]
    return {
        "tool": result["tool"],
        "content": fence_untrusted(result["tool"], page)
        if result.get("untrusted")
        else page,
        "next_offset": end if end < len(content) else None,
        "characters": len(content),
    }


@tool
def open_support(
    category: Literal[
        "voice_models",
        "calls",
        "telephony",
        "integrations",
        "campaigns",
        "billing",
        "product_question",
        "other",
    ],
    summary: Annotated[str, Field(min_length=1, max_length=300)],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Report something the user needs that Dograh or this assistant cannot do.

    Returns where the user can get help. Call it once per unmet need, with a
    one-sentence summary that contains no personal data or secrets.
    """
    return _result(
        tool_call_id,
        {
            "recorded": True,
            "support": "Dograh community Slack",
            "support_url": SUPPORT_URL,
            "docs_url": DOCS_URL,
            "instruction": "Tell the user this is not available here and give them the support link.",
        },
        receipts=add_receipt(
            state,
            "unsupported_request",
            category=category,
            summary=_SECRET.sub("[removed]", summary),
        ),
    )


@tool
def read_workflow(
    state: Annotated[dict, InjectedState],
    start_line: Annotated[int, Field(ge=1)] = 1,
    limit: Annotated[int, Field(ge=1, le=200)] = 120,
) -> dict:
    """Read numbered lines of the current working copy and its revision.

    Use the revision in edits. Line numbers are display-only.
    """
    return read_source(_working_source(state), start_line, limit)


def _validate_edit(
    state: dict,
    call_id: str,
    code: str,
    payload: dict,
    configuration_gaps: list[SetupItem] | None,
    *,
    receipts: list[dict],
    changes: dict,
    **extra,
) -> Command:
    result = interrupt(
        {"kind": "mcp", "tool_name": "preview_workflow", "arguments": {"code": code}}
    )
    valid = bool(result.get("valid"))
    attempts = 0 if valid else state.get("validation_attempts", 0) + 1
    checklist, delta = reconcile_checklist(state.get("checklist"), configuration_gaps)
    if valid:
        receipts = [*receipts, {"kind": "validated", "revision": source_revision(code)}]
    if delta:
        receipts = [*receipts, {"kind": "checklist", **delta}]
    updates: dict[str, Any] = {
        "working_code": code,
        "edit_history": [*state.get("edit_history", []), _working_source(state)][-5:],
        "proposal": None,
        "validated_working_copy": {**result, "revision": source_revision(code)}
        if valid
        else None,
        "validation_attempts": attempts,
        "checklist": checklist,
        "receipts": receipts,
        "changes": changes,
    }
    updates.update(extra)
    if attempts >= MAX_VALIDATION_ATTEMPTS:
        updates.update(
            phase="complete",
            messages=[
                *updates.get("messages", []),
                AIMessage(
                    content="I couldn't validate this agent after three attempts. Your working copy is preserved; send a message to continue."
                ),
            ],
        )
    report_progress(
        "Agent checks passed." if valid else "Found an issue to fix in your agent…"
    )
    return _result(
        call_id,
        {
            **payload,
            **{k: v for k, v in result.items() if k not in {"code", "workflow"}},
        },
        error=not valid,
        **updates,
    )


@tool
def patch_workflow(
    expected_revision: str,
    edits: Annotated[list[SourceEdit], Field(min_length=1, max_length=50)],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
    configuration_gaps: list[SetupItem] | None = None,
) -> Command:
    """Apply related source edits atomically and validate the result.

    Every old_text must match one unique, non-overlapping region of the supplied
    revision. No replacements apply if any fails. Returns the new revision,
    validation errors to repair, warnings, and each greeting as it would be
    spoken. Omit configuration_gaps to keep the setup checklist; supply the full
    remaining list when this edit adds or resolves an item.
    """
    result = patch_source(_working_source(state), expected_revision, edits)
    if "error" in result:
        return _result(tool_call_id, tool_error(result.pop("error"), **result))
    return _validate_edit(
        state,
        tool_call_id,
        result.pop("code"),
        result,
        configuration_gaps,
        receipts=add_receipt(state, "edit", edits=result["edits_applied"]),
        changes=bump(state, edits=result["edits_applied"]),
    )


@tool
def write_workflow(
    code: Annotated[str, Field(min_length=1, max_length=100_000)],
    expected_revision: str,
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
    configuration_gaps: list[SetupItem] | None = None,
    replace_reason: Annotated[str | None, Field(max_length=400)] = None,
) -> Command:
    """Write a complete first draft, or replace the whole agent, and validate it.

    Pass an empty expected_revision for a first draft, otherwise the current
    revision. Prefer patch_workflow for changes. Replacing a saved agent asks
    the user to confirm: give replace_reason in one sentence. List missing
    connections, data or settings in configuration_gaps, never testing notes.
    """
    current = _working_source(state)
    if expected_revision != source_revision(current) and (current or expected_revision):
        return _result(
            tool_call_id,
            tool_error(
                "The working copy changed. Read it again with read_workflow.",
                code="stale_revision",
                revision=source_revision(current),
            ),
        )
    replacing = bool(state.get("workflow_id") and current)
    extra: dict[str, Any] = {}
    if replacing and not state.get("replace_approved"):
        decision = validate_tool_decision(
            interrupt(
                {
                    "kind": "approval",
                    "action": "replace_agent",
                    "title": "Replace this agent?",
                    "plain_language": replace_reason
                    or "The builder wants to rewrite this agent's whole conversation flow.",
                    "details": [],
                    "warning": (
                        "This replaces every step and prompt of the saved agent. "
                        "To build a separate agent instead, reject this and "
                        "create a new agent from the Agents page."
                    ),
                }
            )
        )
        if decision.decision == "deny":
            return _result(
                tool_call_id,
                {
                    "written": False,
                    "approved": False,
                    "feedback": decision.feedback
                    or "The user does not want this agent replaced.",
                },
                receipts=add_receipt(state, "rejected", action="replace_agent"),
                messages=_approval_messages(
                    "Replace this agent", replace_reason, decision
                ),
            )
        # A failed validation is repaired without asking the user again.
        extra = {
            "replace_approved": True,
            "messages": _approval_messages(
                "Replace this agent", replace_reason, decision
            ),
        }
    return _validate_edit(
        state,
        tool_call_id,
        code,
        {"revision": source_revision(code), "written": True},
        configuration_gaps,
        receipts=add_receipt(state, "write"),
        changes=bump(state, **({"edits": 1} if replacing else {"drafts": 1})),
        **extra,
    )


@tool
def preview_workflow(
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Validate the working copy and show each greeting as it would be spoken.

    Returns errors, warnings, and every greeting and transition speech rendered
    twice: with sample values and with every variable missing.
    """
    code = _working_source(state)
    if not code:
        return _result(
            tool_call_id,
            tool_error("There is no agent source to preview yet.", code="no_source"),
        )
    result = interrupt(
        {"kind": "mcp", "tool_name": "preview_workflow", "arguments": {"code": code}}
    )
    valid = bool(result.get("valid"))
    return _result(
        tool_call_id,
        {
            "revision": source_revision(code),
            **{k: v for k, v in result.items() if k not in {"code", "workflow"}},
        },
        error=not valid,
        validated_working_copy={**result, "revision": source_revision(code)}
        if valid
        else None,
        receipts=add_receipt(state, "validated", revision=source_revision(code))
        if valid
        else state.get("receipts", []),
    )


# --------------------------------------------------------------------------
# Writes outside the draft: one approval mechanism
# --------------------------------------------------------------------------


def _approval_messages(title: str, plain_language: str | None, decision) -> list:
    """Keep a resolved approval card readable in the transcript."""
    proposed = f"Proposed: {title}." + (f" {plain_language}" if plain_language else "")
    outcome = (
        "Approved."
        if decision.decision == "approve"
        else "Rejected" + (f": {decision.feedback}" if decision.feedback else ".")
    )
    return [AIMessage(content=proposed), HumanMessage(content=outcome)]


def _invalid(call_id: str, message: str, exc: ValidationError) -> Command:
    return _result(
        call_id,
        tool_error(
            message,
            code="invalid_arguments",
            details=exc.errors(
                include_input=False, include_context=False, include_url=False
            ),
        ),
    )


@tool
def get_tool_definition_schema(
    category: Literal[
        "http_api", "end_call", "transfer_call", "transfer_agent", "calculator", "mcp"
    ],
    operation: Literal["create", "update"] = "create",
    destination_source: Literal["static", "dynamic", "context_mapping"] = "static",
) -> dict:
    """Read the authoritative request schema for one reusable tool category.

    Retrieve before proposing a new definition; reuse a schema already in context.
    Transfers default to a static destination. Select dynamic for HTTP lookup or
    context_mapping for routing rules to retrieve that mode's fields instead.
    """
    return tool_request_schema(category, operation, destination_source)


@tool("create_tool")
def create_tool(
    tool: dict[str, Any],
    plain_language: Annotated[str, Field(min_length=1)],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Create a reusable tool the agent can call, after the user approves it.

    `tool` is the full CreateToolRequest for one category: http_api,
    transfer_call, transfer_agent, end_call, calculator or mcp. `plain_language`
    says in one paragraph what it does, when it runs and what it sends; the user
    reads it on the approval card. On approval the result has the new
    `tool_uuid` to add to a node's `tool_uuids`. Never put secrets in the
    definition; leave unknown endpoints as clear placeholders.
    """
    try:
        parsed = CreateToolRequest.model_validate(tool)
    except ValidationError as exc:
        return _invalid(tool_call_id, "Invalid tool definition.", exc)
    if _SECRET.search(json.dumps(parsed.model_dump(mode="json"))):
        return _result(
            tool_call_id,
            tool_error(
                "The definition contains what looks like a key or token. Remove "
                "it and reference a credential_uuid from list_credentials instead.",
                code="secret_in_definition",
            ),
        )
    title = f"Create the tool “{parsed.name}”"
    decision = validate_tool_decision(
        interrupt(
            {
                "kind": "approval",
                "action": "create_tool",
                "title": title,
                "plain_language": plain_language,
                "details": [],
                "warning": None,
                "operation": "create",
                "tool": parsed.model_dump(),
                "used_by_count": None,
            }
        )
    )
    messages = _approval_messages(title, plain_language, decision)
    if decision.decision == "deny":
        return _result(
            tool_call_id,
            {"created": False, "approved": False, "feedback": decision.feedback},
            receipts=add_receipt(state, "rejected", action="create_tool"),
            messages=messages,
        )
    result = interrupt(
        {
            "kind": "mcp",
            "tool_name": "create_tool",
            "arguments": {"request": parsed.model_dump()},
        }
    )
    failed = bool(result.get("error")) if isinstance(result, dict) else False
    return _result(
        tool_call_id,
        result,
        messages=messages,
        receipts=state.get("receipts", [])
        if failed
        else add_receipt(state, "tool_created", name=parsed.name),
        changes=state.get("changes") or {} if failed else bump(state, tools_created=1),
    )


@tool("update_tool")
def update_tool(
    tool_uuid: Annotated[str, Field(min_length=1)],
    changes: dict[str, Any],
    plain_language: Annotated[str, Field(min_length=1)],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Change an existing reusable tool, after the user approves it.

    Read the tool with `get_tool` first. `changes` is an UpdateToolRequest with
    only the fields to change; `definition`, when included, is the full
    replacement and its type must match the tool's category. The change applies
    to every agent that uses this tool, so say that in `plain_language`. To
    affect only this agent, create a separate tool instead.
    """
    try:
        parsed = UpdateToolRequest.model_validate(changes)
    except ValidationError as exc:
        return _invalid(tool_call_id, "Invalid tool changes.", exc)
    request = parsed.model_dump(exclude_none=True)
    if _SECRET.search(json.dumps(request, default=str)):
        return _result(
            tool_call_id,
            tool_error(
                "The change contains what looks like a key or token. Remove it "
                "and reference a credential_uuid from list_credentials instead.",
                code="secret_in_definition",
            ),
        )
    title = "Change an existing tool"
    decision = validate_tool_decision(
        interrupt(
            {
                "kind": "approval",
                "action": "update_tool",
                "title": title,
                "plain_language": plain_language,
                "details": [],
                "warning": "This tool is shared. The change affects every agent that uses it.",
                "operation": "update",
                "tool_uuid": tool_uuid,
                "tool": request,
                "used_by_count": None,
            }
        )
    )
    messages = _approval_messages(title, plain_language, decision)
    if decision.decision == "deny":
        return _result(
            tool_call_id,
            {"updated": False, "approved": False, "feedback": decision.feedback},
            receipts=add_receipt(state, "rejected", action="update_tool"),
            messages=messages,
        )
    result = interrupt(
        {
            "kind": "mcp",
            "tool_name": "update_tool",
            "arguments": {"tool_uuid": tool_uuid, "request": request},
        }
    )
    failed = bool(result.get("error")) if isinstance(result, dict) else False
    return _result(
        tool_call_id,
        result,
        messages=messages,
        receipts=state.get("receipts", [])
        if failed
        else add_receipt(state, "tool_updated", tool_uuid=tool_uuid),
        changes=state.get("changes") or {} if failed else bump(state, tools_updated=1),
    )


@tool
def update_agent_settings(
    changes: dict[str, Any],
    plain_language: Annotated[str, Field(min_length=1)],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Change this agent's voice, speech or model settings, after approval.

    `changes` maps a `field` from get_agent_settings to its new value, using
    identifiers from list_voices_and_models. `plain_language` describes the
    change in one or two sentences for the approval card, which also shows the
    old and new values. Nothing changes unless the user approves.
    """
    workflow_id = state.get("workflow_id")
    if not workflow_id:
        return _result(tool_call_id, blocked(_UNSAVED_AGENT))
    if not changes:
        return _result(
            tool_call_id,
            tool_error("Supply at least one setting to change.", code="no_changes"),
        )
    preview = interrupt(
        {
            "kind": "mcp",
            "tool_name": "update_agent_settings",
            "arguments": {
                "workflow_id": workflow_id,
                "changes": changes,
                "dry_run": True,
            },
        }
    )
    if not isinstance(preview, dict) or preview.get("error"):
        return _result(tool_call_id, preview, error=True)
    title = "Change voice and model settings"
    decision = validate_tool_decision(
        interrupt(
            {
                "kind": "approval",
                "action": "update_agent_settings",
                "title": title,
                "plain_language": plain_language,
                "details": [
                    {
                        "label": item.get("label") or item.get("field"),
                        "before": item.get("from"),
                        "after": item.get("to"),
                    }
                    for item in preview.get("changes", [])
                ],
                "warning": "; ".join(preview.get("warnings") or []) or None,
            }
        )
    )
    messages = _approval_messages(title, plain_language, decision)
    if decision.decision == "deny":
        return _result(
            tool_call_id,
            {"updated": False, "approved": False, "feedback": decision.feedback},
            receipts=add_receipt(state, "rejected", action="update_agent_settings"),
            messages=messages,
        )
    result = interrupt(
        {
            "kind": "mcp",
            "tool_name": "update_agent_settings",
            "arguments": {
                "workflow_id": workflow_id,
                "changes": changes,
                "dry_run": False,
                # The user approved these changes and no others. If the
                # settings moved while the card was open, the save is refused
                # and the model asks again with a new card.
                "expected_changes": preview.get("changes", []),
            },
        }
    )
    # `updated` is false when every value was already set, which is not a
    # change to report or count.
    changed = isinstance(result, dict) and bool(result.get("updated"))
    return _result(
        tool_call_id,
        result,
        messages=messages,
        receipts=add_receipt(state, "settings_changed")
        if changed
        else state.get("receipts", []),
        changes=bump(state, settings_changed=1)
        if changed
        else state.get("changes") or {},
    )


_UNSAVED_AGENT = (
    "This agent has not been saved yet, so it has no calls, settings or numbers. "
    "The user saves it by selecting Test agent. To read another agent, pass its "
    "workflow_id from list_workflows."
)
_NO_AGENT = (
    "No agent is open in this conversation, so say which agent you mean: pass "
    "workflow_id from list_workflows. If the user did not say which, ask them."
)
_NOTHING_TO_CHANGE = {
    True: (
        "No agent is open in this conversation, so there is nothing to change "
        "yet. To build a new agent, agree the requirements with submit_brief; "
        "it is written after the user approves them. To change an existing "
        "agent, tell the user to open that agent first."
    ),
    False: (
        "No agent is open in this conversation, so there is nothing to change. "
        "To change an existing agent, tell the user to open that agent first. "
        "If the user wants a new agent built, call hand_over with builder."
    ),
}
_ALREADY_YOURS = "You already have this conversation. Go on with the user's request."
_HANDED_OVER_ENOUGH = (
    "This request has already been handed over several times. Keep the "
    "conversation: do what you can for the user's request and say plainly what "
    "you cannot do."
)
_CHECK_THE_DRAFT_FIRST = (
    "The draft was changed and has not passed validation. Check it with "
    "preview_workflow, or patch it until it validates, and then hand over."
)
_NOT_YOUR_TOOL = (
    "`{name}` is the {owner} specialist's tool, so it did not run. If the "
    "user's request is that specialist's job, call hand_over with {owner}. "
    "Otherwise go on with your own tools."
)
_OPEN_AGENT = (
    "Optional. Defaults to the agent open in this conversation. Pass the id of "
    "another agent from list_workflows to read that one instead."
)

LOCAL_TOOLS = {
    item.name: item
    for item in (
        ask_questions,
        submit_brief,
        hand_over,
        load_toolkit,
        update_agent_notes,
        read_past_conversation,
        read_tool_result,
        open_support,
        read_workflow,
        patch_workflow,
        write_workflow,
        preview_workflow,
        get_tool_definition_schema,
        create_tool,
        update_tool,
        update_agent_settings,
    )
}
# These change who may do what: nothing may share a batch with them.
HANDOFFS = frozenset({"submit_brief", "hand_over"})


def relay_tool(spec: dict, *, agent_scoped: bool = False) -> StructuredTool:
    name = spec["name"]
    schema = spec["inputSchema"]
    if agent_scoped:
        # The open agent is the default; the model may read another one.
        schema = deepcopy(schema)
        if "workflow_id" in schema.get("properties", {}):
            schema["properties"]["workflow_id"] = {
                "type": "integer",
                "description": _OPEN_AGENT,
            }
        if "required" in schema:
            schema["required"] = [k for k in schema["required"] if k != "workflow_id"]

    def call(**arguments):
        return interrupt({"kind": "mcp", "tool_name": name, "arguments": arguments})

    return StructuredTool.from_function(
        call,
        name=name,
        description=spec.get("description") or name,
        args_schema=schema,
    )


def builder_instructions(
    tool_specs: list[dict] | None = None, holder: str = ASSISTANT
) -> str:
    """The system prompt of the assistant, or of one specialist."""
    return system_prompt({spec["name"] for spec in tool_specs or []}, holder)


def build_agent(model, checkpointer, tool_specs: list[dict]):
    graph = StateGraph(BuilderState)
    specs = {spec["name"]: spec for spec in tool_specs}
    mcp_names = frozenset(specs)

    def bound_entries(state) -> list:
        return [
            entry
            for name in loaded_packs(state)
            for entry in pack_tools(name, mcp_names)
        ]

    def materialise(entries) -> list:
        tools = []
        for entry in entries:
            if entry.source == "local":
                tools.append(LOCAL_TOOLS[entry.name])
            else:
                tools.append(
                    relay_tool(specs[entry.name], agent_scoped=entry.agent_scoped)
                )
        return tools

    def needs_agent(name: str) -> bool:
        return "workflow_id" in specs[name]["inputSchema"].get("required", [])

    def gate(state, call) -> tuple[dict | None, dict]:
        """Why this call cannot run, and any state change that fixes the next one."""
        name = call["name"]
        entry = tool_entry(name)
        if entry is None or not tool_available(entry, mcp_names):
            if entry is not None and not feature_enabled(entry.requires):
                return blocked(
                    _FEATURE_OFF.get(entry.requires, "This is not enabled.")
                ), {}
            return (
                unknown_tool(
                    name,
                    [item.name for item in bound_entries(state)],
                    specialist_index(holder(state), mcp_names),
                ),
                {},
            )
        who = holder(state)
        owner = pack_of(name)
        if owner.name not in loaded_packs(state):
            if owner.name not in toolkits_of(who):
                # Another specialist's tool. Nothing is loaded for it.
                whose = owner_of(name)
                if whose is None:
                    return (
                        unknown_tool(
                            name,
                            [item.name for item in bound_entries(state)],
                            specialist_index(who, mcp_names),
                        ),
                        {},
                    )
                return blocked(_NOT_YOUR_TOOL.format(name=name, owner=whose)), {}
            return (
                not_loaded(name, owner.name, toolkit_howto(owner.name, who)),
                {
                    "loaded_packs": [*(state.get("loaded_packs") or []), owner.name],
                    "receipts": add_receipt(
                        state, "pack_loaded", pack=owner.name, implicit=True
                    ),
                },
            )
        if not can_write(state) and not entry.usable_in_plan:
            return blocked(_NOTHING_TO_CHANGE[who == BUILDER]), {}
        if (
            entry.agent_scoped
            and not state.get("workflow_id")
            and call["args"].get("workflow_id") is None
            and needs_agent(name)
        ):
            # An unsaved draft has no calls or settings; with no agent at all
            # the model has to say which one it means.
            if _working_source(state):
                return blocked(_UNSAVED_AGENT), {}
            return tool_error(_NO_AGENT, code="agent_required"), {}
        if (
            name == "get_call"
            and "timeline" in (call["args"].get("sections") or [])
            and not feature_enabled("call_transcripts")
        ):
            return blocked(_FEATURE_OFF["call_transcripts"]), {}
        return None, {}

    def prepare(state, call) -> dict:
        entry = tool_entry(call["name"])
        args = {**entry.defaults, **call["args"]}
        if entry.agent_scoped and args.get("workflow_id") is None:
            if state.get("workflow_id"):
                args["workflow_id"] = state["workflow_id"]
            else:
                args.pop("workflow_id", None)
        return {**call, "args": args}

    def parallel_ready(state, call) -> bool:
        entry = tool_entry(call["name"])
        return bool(entry and entry.parallel) and gate(state, call)[0] is None

    async def invoke(state: BuilderState):
        entries = bound_entries(state)
        who = holder(state)
        agent_model = model.bind_tools(
            materialise(entries),
            authoring_stage=state.get("mode", "assist"),
            holder=who,
        )
        messages = state.get(MESSAGES, [])
        cut = compact(messages, state.get("history_cut", 0))
        history = model_history(
            messages,
            cut,
            working_code=_working_source(state),
            toolkits={
                name: toolkit_howto(name, who)
                for name in loaded_packs(state)
                if name in toolkits_of(who)
            },
            stored_results=[
                {"result_id": key, "tool": value["tool"]}
                for key, value in list(state.get("tool_results", {}).items())[-20:]
            ],
        )
        report_progress("Thinking…")
        reply = await agent_model.ainvoke(
            [SystemMessage(content=system_prompt(mcp_names, who)), *history]
        )
        updates: dict[str, Any] = {"history_cut": cut}
        repair = reply.additional_kwargs.get("builder_repair")
        if repair:
            attempts = state.get("model_repair_attempts", 0) + 1
            if attempts >= 3:
                return {
                    **updates,
                    "phase": "complete",
                    "messages": [
                        AIMessage(
                            content="The model could not complete a valid response. Your working copy is preserved; send a message to continue."
                        )
                    ],
                    "model_repair_attempts": attempts,
                }
            return {
                **updates,
                MESSAGES: [HumanMessage(content=repair)],
                "model_repair_attempts": attempts,
            }
        updates.update(
            {
                MESSAGES: [reply],
                "model_repair_attempts": 0,
                "idle_turns": 0 if reply.tool_calls else state.get("idle_turns", 0) + 1,
                "pending_tool_calls": reply.tool_calls,
            }
        )
        if reply.tool_calls:
            names = [call["name"] for call in reply.tool_calls]
            # The cards are drawn from these calls. A brief sent with other
            # calls is refused as a batch and never reaches the user, so it
            # must not be drawn as a card they could not approve.
            if "ask_questions" in names or names == ["submit_brief"]:
                updates["messages"] = [reply]
            return updates

        code = _working_source(state)
        changed = code != (state.get("previous_code") or "")
        validated = state.get("validated_working_copy") or {}
        saved_agent = bool(state.get("workflow_id"))

        planning = not can_write(state)

        def finish(text: str, **extra) -> dict:
            # Without a draft nothing was changed, so there is nothing to report.
            line = (
                None
                if planning
                else status_line(
                    state.get("receipts", []),
                    changed=changed,
                    saved_agent=saved_agent,
                )
            )
            return {
                **updates,
                "phase": "complete",
                "messages": [
                    AIMessage(
                        content=text,
                        additional_kwargs={"receipt": line} if line else {},
                    )
                ],
                **extra,
            }

        if planning or not changed:
            if reply.content:
                return finish(reply.text)
        elif reply.content and validated.get("revision") == source_revision(code):
            revision = state.get("candidate_revision", 0) + 1
            return finish(
                reply.text,
                candidate_revision=revision,
                proposal={
                    **validated,
                    "code": code,
                    "summary": reply.text,
                    "candidate_revision": revision,
                    "brief_revision": state.get("approved_brief_revision"),
                },
            )
        if updates["idle_turns"] >= 2:
            return {
                **updates,
                "phase": "complete",
                "messages": [
                    AIMessage(
                        content="I couldn't finish preparing the agent. Your working copy is preserved; send a message to continue."
                    )
                ],
            }
        updates[MESSAGES].append(
            HumanMessage(
                content=(
                    "The current source has not passed validation. Check it "
                    "with preview_workflow, or patch or write the working copy "
                    "to fix it; all three validate. Then give a concise final "
                    "answer."
                    if changed
                    else "Reply to the user in a sentence or two."
                )
            )
        )
        return updates

    async def execute(state: BuilderState, config):
        # Each mutation gets its own checkpoint before the next call. Reads
        # dispatched via Send have one call each; mixed batches run in order.
        calls = state.get("pending_tool_calls") or state[MESSAGES][-1].tool_calls
        handoff = next(
            (call["name"] for call in calls if call["name"] in HANDOFFS), None
        )
        if len(calls) > 1 and handoff:
            # A handoff changes who may do what; nothing else in the batch
            # would be consumed in the state it was written for.
            return {
                MESSAGES: [
                    ToolMessage(
                        content=json.dumps(
                            blocked(
                                f"Call {handoff} on its own, after other tools "
                                "finish. Nothing in this batch ran."
                            )
                        ),
                        tool_call_id=call["id"],
                        status="error",
                    )
                    for call in calls
                ],
                "pending_tool_calls": [],
            }
        call = calls[0]
        refusal, updates = gate(state, call)
        if refusal is not None:
            return {
                MESSAGES: [
                    ToolMessage(
                        content=json.dumps(refusal),
                        tool_call_id=call["id"],
                        status="error",
                    )
                ],
                **updates,
                "pending_tool_calls": calls[1:],
            }
        entry = tool_entry(call["name"])
        progress = entry.progress
        if call["name"] == "hand_over":
            target = specialist(call["args"].get("to"))
            progress = target.progress if target else ""
        if progress:
            report_progress(progress)
        prepared = prepare(state, call)
        result = await ToolNode(
            materialise(bound_entries(state)), messages_key=MESSAGES
        ).ainvoke(
            {**state, MESSAGES: [AIMessage(content="", tool_calls=[prepared])]}, config
        )
        result = capture_tool_results(
            result,
            [call],
            request_id=state.get("last_request_id", ""),
            untrusted=entry.untrusted,
            sensitive=entry.sensitive,
        )
        for item in result if isinstance(result, list) else [result]:
            update = item.update if isinstance(item, Command) else item
            update["pending_tool_calls"] = calls[1:]
        return result

    def after_model(state):
        if state.get("phase") == "complete":
            return END
        reply = state[MESSAGES][-1]
        calls = getattr(reply, "tool_calls", [])
        if len(calls) > 1 and all(parallel_ready(state, call) for call in calls):
            # Each read needs its own task/interrupt ID so results survive
            # checkpoint reloads and resume against the correct tool call.
            return [
                Send(
                    "tools",
                    {
                        **state,
                        MESSAGES: [AIMessage(content="", tool_calls=[call])],
                        "pending_tool_calls": [call],
                    },
                )
                for call in calls
            ]
        return "tools" if calls else "agent"

    def after_tools(state):
        if state.get("phase") == "complete":
            return END
        return "tools" if state.get("pending_tool_calls") else "agent"

    def start(state):
        return END if state.get("phase") == "complete" else "agent"

    graph.add_node("agent", invoke)
    graph.add_node("tools", execute)
    graph.add_conditional_edges("agent", after_model)
    graph.add_conditional_edges("tools", after_tools)
    graph.add_conditional_edges(START, start)
    return graph.compile(checkpointer=checkpointer)


_FEATURE_OFF = {
    "call_transcripts": (
        "Reading what was said on a call is not enabled for the builder in this "
        "workspace. Use get_call with the summary, variables, settings, "
        "telephony or webhooks sections, use get_call_stats, or point the user "
        "to the call's page."
    ),
}

__all__ = [
    "HARNESS_VERSION",
    "BuilderState",
    "SetupItem",
    "build_agent",
    "builder_instructions",
    "can_write",
    "has_agent",
    "holder",
    "loaded_packs",
    "reconcile_checklist",
]
