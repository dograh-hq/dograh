from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.services.workflow.authoring.contracts import CallBrief


class BuilderPlanDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    brief_revision: int = Field(ge=1, strict=True)
    decision: Literal["approve", "revise"]
    feedback: str = Field(default="", max_length=12000)

    @model_validator(mode="after")
    def check_feedback(self):
        if self.decision == "revise" and not self.feedback:
            raise ValueError("Describe the changes you want to the requirements")
        if self.decision == "approve" and self.feedback:
            raise ValueError("Request changes to send feedback before building")
        return self


class BuilderPlanApproval(BuilderPlanDecision):
    interrupt_id: str = Field(min_length=1)


class BuilderToolDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: Literal["approve", "deny"]
    feedback: str = Field(default="", max_length=12000)

    @model_validator(mode="after")
    def check_feedback(self):
        if self.decision == "approve" and self.feedback:
            raise ValueError(
                "Approve applies the change as shown; reject to send feedback"
            )
        return self


class BuilderToolApproval(BuilderToolDecision):
    interrupt_id: str = Field(min_length=1)


class BuilderQuestion(BaseModel):
    id: str
    title: str
    kind: Literal["single", "multiple", "text"]
    options: list[str] = Field(default_factory=list)
    allow_custom: bool = True


class BuilderApprovalDetail(BaseModel):
    """One row of an approval card: a labelled value, or a change from one to another."""

    label: str
    value: Any = None
    before: Any = None
    after: Any = None


class BuilderInterrupt(BaseModel):
    id: str
    kind: Literal["questions", "plan_approval", "mcp", "approval"]
    brief: CallBrief | None = None
    brief_revision: int | None = None
    questions: list[BuilderQuestion] = Field(default_factory=list)
    # A question card can be skipped; the builder then states its assumptions.
    skippable: bool = False
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    # approval: a change outside the draft that the user must approve first.
    action: (
        Literal["create_tool", "update_tool", "update_agent_settings", "replace_agent"]
        | None
    ) = None
    title: str | None = None
    plain_language: str | None = None
    details: list[BuilderApprovalDetail] = Field(default_factory=list)
    warning: str | None = None
    # Tool approvals also carry the definition so the card can show it.
    operation: Literal["create", "update"] | None = None
    tool: dict[str, Any] | None = None
    tool_uuid: str | None = None
    # Number of workflows that reference the tool being edited; null until the
    # count query ships. The card still warns that edits affect every workflow.
    used_by_count: int | None = None


class BuilderMessage(BaseModel):
    id: str
    role: Literal["user", "assistant"]
    content: str
    # What ran in the turn, stated by the harness: "Applied 2 edits. Validated."
    receipt: str | None = None
    # A resolved card kept in the transcript, e.g. the approved requirements.
    card: dict[str, Any] | None = None


class BuilderProposal(BaseModel):
    name: str
    code: str
    summary: str
    workflow: dict[str, Any]


class BuilderChecklistItem(BaseModel):
    id: str
    text: str
    kind: str = "other"
    status: Literal["open", "done"] = "open"
    # Where in the product this item is resolved, when there is one place.
    href: str | None = None


class BuilderNotes(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    purpose: str = Field(default="", max_length=2000)
    decisions: str = Field(default="", max_length=2000)
    findings: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def within_cap(self):
        if len(self.purpose) + len(self.decisions) + len(self.findings) > 2000:
            raise ValueError("Agent notes are limited to 2,000 characters in total")
        return self


class BuilderMemory(BaseModel):
    notes: BuilderNotes = Field(default_factory=BuilderNotes)
    checklist: list[BuilderChecklistItem] = Field(default_factory=list)


class BuilderMemoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notes: BuilderNotes | None = None
    # Checklist item id to its new status.
    checklist: dict[str, Literal["open", "done"]] | None = None


class BuilderConversation(BaseModel):
    id: UUID
    title: str
    status: Literal["open", "closed"]
    read_only: bool
    workflow_id: int | None = None
    created_at: datetime
    last_activity_at: datetime
    # When an idle conversation will be replaced by a new one.
    expires_at: datetime | None = None
    changes_summary: str = "No changes"
    continued_from: UUID | None = None
    can_restore: bool = False
    can_undo: bool = False


class BuilderConversationList(BaseModel):
    conversations: list[BuilderConversation]


class BuilderRenameRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)


class BuilderSession(BaseModel):
    id: UUID
    workflow_id: int | None = None
    workflow_revision: str | None = None
    checkpoint: str | None = None
    messages: list[BuilderMessage] = Field(default_factory=list)
    pending: list[BuilderInterrupt] = Field(default_factory=list)
    proposal: BuilderProposal | None = None
    can_continue: bool = False
    model: str | None = None
    active_run_id: UUID | None = None
    run_status: (
        Literal["queued", "running", "completed", "failed", "cancelled"] | None
    ) = None
    # Who has the conversation: the assistant, or the specialist it was handed
    # to (builder, calls, telephony, voice, integrations, knowledge).
    holder: str | None = None
    # What may be written. assist: anyone but the builder has the conversation.
    # plan: the builder has it and there is no agent to write to yet. build:
    # the builder is editing a draft.
    mode: Literal["assist", "plan", "build"] | None = None
    loaded_packs: list[str] = Field(default_factory=list)
    notes: BuilderNotes = Field(default_factory=BuilderNotes)
    checklist: list[BuilderChecklistItem] = Field(default_factory=list)
    changes: dict[str, int] = Field(default_factory=dict)
    receipts: list[dict[str, Any]] = Field(default_factory=list)
    harness_version: int | None = None
    conversation: BuilderConversation | None = None
    # The conversation before this one, shown collapsed above a fresh one.
    previous: BuilderConversation | None = None


class BuilderCancelResponse(BaseModel):
    cancel_requested: bool


class BuilderTurnRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    request_id: UUID
    workflow_id: int | None = None
    checkpoint: str | None = None
    message: str | None = Field(default=None, min_length=1, max_length=12000)
    answers: dict[str, dict[str, list[str]]] | None = None
    # Continue without answering the pending question card.
    skip_questions: bool = False
    approval: BuilderPlanApproval | None = None
    tool_approval: BuilderToolApproval | None = None
    # A starting choice the user picked, by the name of the specialist it
    # belongs to. That specialist takes the conversation for this message; a
    # name the server does not offer is ignored.
    capability: str | None = Field(default=None, pattern=r"^[a-z_]{1,40}$")

    @model_validator(mode="after")
    def exclusive_input(self):
        if (
            sum(
                bool(value) if isinstance(value, bool) else value is not None
                for value in (
                    self.message,
                    self.answers,
                    self.skip_questions,
                    self.approval,
                    self.tool_approval,
                )
            )
            > 1
        ):
            raise ValueError(
                "Send a message, question answers, a requirements decision, "
                "or an approval decision"
            )
        return self


class BuilderSaveRequest(BaseModel):
    checkpoint: str
    workflow_id: int | None = None


class BuilderSaveResponse(BaseModel):
    workflow_id: int


class BuilderRevertResponse(BaseModel):
    workflow_id: int
