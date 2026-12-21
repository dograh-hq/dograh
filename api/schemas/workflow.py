from datetime import datetime
from typing import Any, Dict, Literal

from pydantic import BaseModel, Field

from api.enums import CallType


class WorkflowLayoutNode(BaseModel):
    id: str
    type: str


class WorkflowLayoutEdge(BaseModel):
    source: str
    target: str


class WorkflowLayoutRequest(BaseModel):
    """An unsaved canvas, reduced to what the layout needs."""

    nodes: list[WorkflowLayoutNode] = Field(max_length=1000)
    edges: list[WorkflowLayoutEdge] = Field(max_length=5000)
    rankdir: Literal["TB", "LR"] = "TB"


class WorkflowNodePosition(BaseModel):
    id: str
    x: float
    y: float


class WorkflowLayoutResponse(BaseModel):
    positions: list[WorkflowNodePosition]


class WorkflowRunResponseSchema(BaseModel):
    id: int
    workflow_id: int
    workflow_name: str | None = None
    version_number: int | None = None
    name: str
    mode: str
    created_at: datetime
    is_completed: bool
    transcript_url: str | None
    recording_url: str | None
    user_recording_url: str | None = None
    bot_recording_url: str | None = None
    transcript_public_url: str | None = None
    recording_public_url: str | None = None
    user_recording_public_url: str | None = None
    bot_recording_public_url: str | None = None
    public_access_token: str | None = None
    cost_info: Dict[str, Any] | None
    usage_info: Dict[str, Any] | None = None
    definition_id: int | None  # This is for backward compatibility
    initial_context: dict | None = None
    gathered_context: dict | None = None
    call_type: CallType
    logs: Dict[str, Any] | None = None
    annotations: Dict[str, Any] | None = None
    langfuse_trace_url: str | None = Field(
        default=None,
        description="Trace in the organization's connected Langfuse project.",
    )
