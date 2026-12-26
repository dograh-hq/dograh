"""Authoring validation for greetings, separate from legacy runtime parsing."""

from pydantic import ValidationError

from api.schemas.answer_supervisor import resolve_listening_window_ms
from api.services.workflow.dto import NodeType, ReactFlowDTO
from api.services.workflow.errors import ItemKind, WorkflowError


def validate_greeting_recordings(
    workflow_definition: dict | None,
) -> list[WorkflowError]:
    if not workflow_definition:
        return []
    nodes = workflow_definition.get("nodes")
    if not isinstance(nodes, list):
        return []

    errors: list[WorkflowError] = []
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != NodeType.startNode.value:
            continue
        data = node.get("data")
        if not isinstance(data, dict) or data.get("greeting_type") != "audio":
            continue
        recording_id = data.get("greeting_recording_id")
        if recording_id is None or (
            isinstance(recording_id, str) and not recording_id.strip()
        ):
            node_id = node.get("id")
            errors.append(
                WorkflowError(
                    kind=ItemKind.node,
                    id=node_id if isinstance(node_id, str) else None,
                    field="data.greeting_recording_id",
                    message="Select a greeting recording for pre-recorded audio",
                )
            )
    return errors


def validate_delayed_start(dto: ReactFlowDTO) -> list[WorkflowError]:
    """Reject a Delayed Start duration that every call would fail on.

    Call setup resolves the listening window with
    ``resolve_listening_window_ms``, which raises for a duration outside
    0-10 seconds when Delayed Start is on. Run the same check at publish
    time so the workflow is rejected instead of every call failing.
    """
    errors: list[WorkflowError] = []
    for node in dto.nodes:
        if node.type != NodeType.startNode.value:
            continue
        try:
            resolve_listening_window_ms(node.data)
        except ValidationError:
            errors.append(
                WorkflowError(
                    kind=ItemKind.node,
                    id=node.id,
                    field="data.delayed_start_duration",
                    message="Delay duration must be between 0 and 10 seconds",
                )
            )
    return errors
