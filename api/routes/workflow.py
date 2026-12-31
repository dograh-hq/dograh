import json
import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from httpx import HTTPStatusError, RequestError
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from api.constants import DEPLOYMENT_MODE
from api.db import db_client
from api.db.agent_trigger_client import TriggerPathConflictError
from api.db.models import UserModel
from api.db.workflow_template_client import WorkflowTemplateClient
from api.enums import (
    CallType,
    PostHogEvent,
    StorageBackend,
    WorkflowRunMode,
    WorkflowStatus,
)
from api.errors import BlockedOutboundDestination
from api.mcp_server.ts_bridge import TsBridgeError
from api.schemas.prompt_preview import (
    PromptPreviewRequest,
    PromptPreviewResponse,
    PromptReplayRequest,
    PromptReplayResponse,
)
from api.schemas.storage import UploadForm
from api.schemas.workflow import (
    WorkflowLayoutRequest,
    WorkflowLayoutResponse,
    WorkflowRunResponseSchema,
)
from api.schemas.workflow_configurations import WorkflowConfigurationDefaults
from api.sdk_expose import sdk_expose
from api.services import account_policy
from api.services.authz.context import (
    AuthContext,
    ensure_permission,
    get_auth_context,
    require,
)
from api.services.authz.permissions import Perm
from api.services.authz.redaction import redact_run, redact_runs
from api.services.configuration.ai_model_configuration import (
    WORKFLOW_MODEL_CONFIGURATION_V2_OVERRIDE_KEY,
)
from api.services.configuration.masking import (
    mask_workflow_configurations,
    mask_workflow_definition,
    merge_workflow_api_keys,
)
from api.services.content_access import record_access, record_runs
from api.services.direct_uploads import create_upload_form
from api.services.mps_service_key_client import mps_service_key_client
from api.services.posthog_tenant import capture_tenant_event
from api.services.reports import generate_workflow_report_csv
from api.services.storage import storage_fs
from api.services.upload_limits import AMBIENT_NOISE
from api.services.workflow.configuration_policy import (
    ExternalPBXConfigurationDisabledError,
    WorkflowConfigurationNotFoundError,
    apply_external_pbx_mapping_policy,
)
from api.services.workflow.destinations import (
    WorkflowDestinationError,
    validate_workflow_destinations,
)
from api.services.workflow.dto import ReactFlowDTO, sanitize_workflow_definition
from api.services.workflow.duplicate import duplicate_workflow
from api.services.workflow.errors import ItemKind, WorkflowError
from api.services.workflow.greeting_validation import (
    validate_delayed_start,
    validate_greeting_recordings,
)
from api.services.workflow.initial_context import run_template_context
from api.services.workflow.jinja_validation import (
    validate_workflow_jinja_templates,
)
from api.services.workflow.layout import tidy_positions
from api.services.workflow.prompt_preview import (
    PromptPreviewGraphError,
    build_prompt_preview,
    prewarm_published_prompts,
)
from api.services.workflow.run_creation import prepare_workflow_run_inputs
from api.services.workflow.run_usage_response import (
    format_public_cost_info,
    format_public_usage_info,
)
from api.services.workflow.tool_name_validation import (
    validate_workflow_tool_name_collisions,
)
from api.services.workflow.trigger_paths import (
    TriggerPathIssue,
    ensure_trigger_paths,
    extract_trigger_paths,
    regenerate_trigger_uuids,
    trigger_path_to_node_id,
    validate_trigger_paths,
)
from api.services.workflow.workflow_graph import (
    WorkflowGraph,
    validate_node_instance_constraints,
    validate_unique_transition_tool_names,
)
from api.utils.artifacts import artifact_url
from api.utils.recording_artifacts import (
    get_recording_storage_key,
    has_recording_track,
)
from api.utils.storage_keys import is_plain_filename
from api.utils.url_security import hosted
from api.utils.workflow_revision import DraftChangedError, draft_revision

router = APIRouter(prefix="/workflow")


class ValidateWorkflowResponse(BaseModel):
    is_valid: bool
    errors: list[WorkflowError]


def _trigger_conflict_http_exception(
    workflow_definition: dict | None, conflicting_paths: list[str]
) -> HTTPException:
    """Build a 409 with the same detail shape as validate's 422 so the editor
    can highlight the offending trigger node(s) using the same code path."""
    path_to_node = (
        trigger_path_to_node_id(workflow_definition) if workflow_definition else {}
    )
    errors: list[WorkflowError] = [
        WorkflowError(
            kind=ItemKind.node,
            id=path_to_node.get(p),
            field="data.trigger_path",
            message=(
                "Trigger path is already in use. Please choose another one "
                "or leave empty to use a unique one generated by the server."
            ),
        )
        for p in conflicting_paths
    ]
    return HTTPException(
        status_code=409,
        detail=ValidateWorkflowResponse(is_valid=False, errors=errors).model_dump(),
    )


def _trigger_path_validation_http_exception(
    issues: list[TriggerPathIssue],
) -> HTTPException:
    errors = [
        WorkflowError(
            kind=ItemKind.node,
            id=issue.node_id,
            field="data.trigger_path",
            message=issue.message,
        )
        for issue in issues
    ]
    return HTTPException(
        status_code=422,
        detail=ValidateWorkflowResponse(is_valid=False, errors=errors).model_dump(),
    )


async def _validate_workflow_definition(
    workflow_definition: dict | None,
    organization_id: int,
    exclude_workflow_id: int | None = None,
) -> list[WorkflowError]:
    """Run DTO, greeting, graph, tool-name, and trigger checks on a definition.

    Returns the list of errors (empty if the definition is valid). This is
    the single source of truth for "is this workflow valid?" — used by the
    /validate route (read-only audit) and the /publish route (gate).
    """
    errors: list[WorkflowError] = []
    if not workflow_definition:
        return errors

    # ----------- DTO Validation ------------
    dto: ReactFlowDTO | None = None
    try:
        dto = ReactFlowDTO.model_validate(workflow_definition)
    except ValidationError as exc:
        errors.extend(_transform_schema_errors(exc, workflow_definition))

    errors.extend(validate_greeting_recordings(workflow_definition))

    # ----------- Graph Validation if DTO is valid ------------
    try:
        if dto:
            WorkflowGraph(dto)
    except ValueError as e:
        errors.extend(e.args[0])

    if dto:
        errors.extend(validate_delayed_start(dto))

    # ----------- Trigger Path Format Check ------------
    for issue in validate_trigger_paths(workflow_definition):
        errors.append(
            WorkflowError(
                kind=ItemKind.node,
                id=issue.node_id,
                field="data.trigger_path",
                message=issue.message,
            )
        )

    # ----------- Jinja Template Syntax Check ------------
    errors.extend(validate_workflow_jinja_templates(workflow_definition))
    errors.extend(await validate_workflow_destinations(workflow_definition))

    errors.extend(
        await validate_workflow_tool_name_collisions(
            workflow_definition,
            organization_id,
        )
    )

    # ----------- Trigger Path Conflict Check ------------
    trigger_paths = extract_trigger_paths(workflow_definition)
    if trigger_paths:
        conflicts = await db_client.check_trigger_path_conflicts(
            trigger_paths=trigger_paths,
            exclude_workflow_id=exclude_workflow_id,
        )
        if conflicts:
            path_to_node = trigger_path_to_node_id(workflow_definition)
            for conflicting_path in conflicts:
                errors.append(
                    WorkflowError(
                        kind=ItemKind.node,
                        id=path_to_node.get(conflicting_path),
                        field="data.trigger_path",
                        message=(
                            "Trigger path is already in use. Please choose "
                            "another one or leave empty to use a unique one "
                            "generated by the server."
                        ),
                    )
                )

    return errors


def _validation_errors_http_exception(
    errors: list[WorkflowError], status_code: int = 422
) -> HTTPException:
    """Wrap a list of validation errors in the response shape clients expect."""
    return HTTPException(
        status_code=status_code,
        detail=ValidateWorkflowResponse(is_valid=False, errors=errors).model_dump(),
    )


def _node_instance_validation_errors(
    workflow_definition: dict | None,
) -> list[WorkflowError]:
    """Validate spec-driven max_instances without requiring a complete draft."""
    if not workflow_definition:
        return []
    nodes = workflow_definition.get("nodes")
    if not isinstance(nodes, list):
        return []

    node_types = [
        node.get("type")
        for node in nodes
        if isinstance(node, dict) and isinstance(node.get("type"), str)
    ]
    return validate_node_instance_constraints(
        node_types,
        enforce_min_instances=False,
    )


def _transition_tool_name_validation_errors(
    workflow_definition: dict | None,
) -> list[WorkflowError]:
    """Validate transition names without requiring a complete draft DTO."""
    if not workflow_definition:
        return []
    edges = workflow_definition.get("edges")
    if not isinstance(edges, list):
        return []

    transitions: list[tuple[str, str, str]] = []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        edge_id = edge.get("id")
        source = edge.get("source")
        data = edge.get("data")
        label = data.get("label") if isinstance(data, dict) else None
        if (
            isinstance(edge_id, str)
            and isinstance(source, str)
            and isinstance(label, str)
            and label
        ):
            transitions.append((edge_id, source, label))

    return validate_unique_transition_tool_names(transitions)


class CallDispositionCodes(BaseModel):
    disposition_codes: list[str] = []


class WorkflowResponse(BaseModel):
    id: int
    name: str
    status: str
    created_at: datetime
    workflow_definition: dict
    current_definition_id: int | None
    template_context_variables: dict | None = None
    call_disposition_codes: CallDispositionCodes | None = None
    total_runs: int | None = None
    workflow_configurations: dict | None = None
    version_number: int | None = None
    version_status: str | None = None
    draft_revision: str | None = None
    workflow_uuid: str | None = None
    # Analytics attribution: how the agent was first created ("builder" |
    # "template" | "blank" | "unknown") and whether the builder was later used
    # to edit it. Used to stamp workflow_origin on editor/test events.
    created_via: str | None = None
    builder_edited: bool = False


class WorkflowListResponse(BaseModel):
    """Lightweight response for workflow listings (excludes large fields)."""

    id: int
    name: str
    status: str
    created_at: datetime
    total_runs: int
    folder_id: int | None = None
    workflow_uuid: str | None = None


class MoveWorkflowToFolderRequest(BaseModel):
    """Move a workflow into a folder, or to "Uncategorized" when null."""

    folder_id: int | None = None


class WorkflowCountResponse(BaseModel):
    """Response for workflow count endpoint."""

    total: int
    active: int
    archived: int
    uncategorized: int


class WorkflowTemplateResponse(BaseModel):
    id: int
    template_name: str
    template_description: str
    template_json: dict
    created_at: datetime


class CreateWorkflowRequest(BaseModel):
    name: str
    workflow_definition: dict


class DuplicateTemplateRequest(BaseModel):
    template_id: int
    workflow_name: str


class UpdateWorkflowRequest(BaseModel):
    name: str | None = None
    workflow_definition: dict | None = None
    template_context_variables: dict | None = None
    # Typed so field constraints (e.g. the max_call_duration cap) are
    # enforced by FastAPI; extra="allow" keeps passthrough keys like
    # model_configuration_override intact.
    workflow_configurations: WorkflowConfigurationDefaults | None = None


class UpdateWorkflowVersionMetadataRequest(BaseModel):
    """Omitted fields are preserved on edits. Null clears a release note."""

    model_config = ConfigDict(extra="forbid")

    version_name: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
        ]
        | None
    ) = None
    change_description: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
        ]
        | None
    ) = None


class PublishWorkflowRequest(UpdateWorkflowVersionMetadataRequest):
    expected_draft_revision: str | None = Field(default=None, max_length=64)


class WorkflowVersionMetadataResponse(BaseModel):
    id: int
    version_name: str | None
    change_description: str | None


class WorkflowVersionResponse(BaseModel):
    id: int
    version_number: int
    status: str
    draft_revision: str | None = None
    created_at: datetime
    published_at: datetime | None = None
    version_name: str | None = None
    change_description: str | None = None
    workflow_json: dict
    workflow_configurations: dict | None = None
    template_context_variables: dict | None = None


class UpdateWorkflowStatusRequest(BaseModel):
    status: str  # "active" or "archived"


class CreateWorkflowRunRequest(BaseModel):
    mode: str
    name: str


class CreateWorkflowRunResponse(BaseModel):
    id: int
    workflow_id: int
    name: str
    mode: str
    created_at: datetime
    definition_id: int
    initial_context: dict | None = None


class CreateWorkflowTemplateRequest(BaseModel):
    call_type: Literal[CallType.INBOUND.value, CallType.OUTBOUND.value]
    use_case: str
    activity_description: str


@router.post("/layout", response_model=WorkflowLayoutResponse)
async def layout_workflow(
    payload: WorkflowLayoutRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
):
    """Tidy Up positions for an unsaved canvas, using the same layout applied
    when an agent is first created. Nothing is persisted."""
    try:
        positions = await tidy_positions(
            [node.model_dump() for node in payload.nodes],
            [edge.model_dump() for edge in payload.edges],
            rankdir=payload.rankdir,
        )
    except TsBridgeError as exc:
        logger.warning(f"Tidy Up layout failed: {exc}")
        raise HTTPException(503, "Layout is unavailable right now. Try again.")
    return WorkflowLayoutResponse(positions=positions)


@router.post("/{workflow_id}/validate")
async def validate_workflow(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> ValidateWorkflowResponse:
    """
    Validate all nodes in a workflow to ensure they have required fields.

    Args:
        workflow_id: The ID of the workflow to validate
        user: The authenticated user

    Returns:
        Object indicating if workflow is valid and any invalid nodes/edges
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )

    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    # Validate draft if it exists (user is editing), else validate published
    draft = await db_client.get_draft_version(workflow_id)
    workflow_definition = (
        draft.workflow_json if draft else workflow.released_definition.workflow_json
    )

    errors = await _validate_workflow_definition(
        workflow_definition,
        organization_id=user.selected_organization_id,
        exclude_workflow_id=workflow_id,
    )

    if errors:
        raise _validation_errors_http_exception(errors)

    return ValidateWorkflowResponse(is_valid=True, errors=[])


def _transform_schema_errors(
    exc: ValidationError, workflow_definition: dict
) -> list[WorkflowError]:
    out: list[WorkflowError] = []

    for err in exc.errors():
        loc = err["loc"]
        idx = workflow_definition[loc[0]][loc[1]]["id"]

        kind: ItemKind = ItemKind.node if loc[0] == "nodes" else ItemKind.edge

        out.append(
            WorkflowError(
                kind=kind,
                id=idx,
                field=".".join(str(p) for p in err["loc"][2:]) or None,
                message=err["msg"].capitalize(),
            )
        )
    return out


@router.post(
    "/create/definition",
    **sdk_expose(
        method="create_workflow",
        description="Create a new workflow from a workflow definition.",
    ),
)
async def create_workflow(
    request: CreateWorkflowRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Create a new workflow from the client

    Args:
        request: The create workflow request
        user: The user to create the workflow for
    """
    # Auto-mint trigger_path for any trigger node that didn't ship one so
    # clients don't need to generate UUIDs themselves.
    workflow_definition = ensure_trigger_paths(request.workflow_definition)
    trigger_path_issues = validate_trigger_paths(workflow_definition)
    if trigger_path_issues:
        raise _trigger_path_validation_http_exception(trigger_path_issues)
    instance_errors = _node_instance_validation_errors(workflow_definition)
    if instance_errors:
        raise _validation_errors_http_exception(instance_errors)
    transition_errors = _transition_tool_name_validation_errors(workflow_definition)
    if transition_errors:
        raise _validation_errors_http_exception(transition_errors)
    destination_errors = await validate_workflow_destinations(workflow_definition)
    if destination_errors:
        raise _validation_errors_http_exception(destination_errors)
    tool_name_errors = await validate_workflow_tool_name_collisions(
        workflow_definition,
        user.selected_organization_id,
    )
    if tool_name_errors:
        raise _validation_errors_http_exception(tool_name_errors)

    jinja_errors = validate_workflow_jinja_templates(workflow_definition)
    if jinja_errors:
        raise _validation_errors_http_exception(jinja_errors, status_code=422)

    # Validate trigger path uniqueness BEFORE creating the workflow so we
    # don't leave an orphaned workflow record when the trigger conflicts.
    trigger_paths = (
        extract_trigger_paths(workflow_definition) if workflow_definition else []
    )
    if trigger_paths:
        try:
            await db_client.assert_trigger_paths_available(
                trigger_paths=trigger_paths,
            )
        except TriggerPathConflictError as e:
            raise _trigger_conflict_http_exception(workflow_definition, e.trigger_paths)

    await account_policy.consume(
        "workflow.create", user.selected_organization_id, user=user
    )
    workflow = await db_client.create_workflow(
        request.name,
        workflow_definition,
        user.id,
        user.selected_organization_id,
    )

    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.WORKFLOW_CREATED,
        organization_id=user.selected_organization_id,
        properties={
            "workflow_uuid": workflow.workflow_uuid,
            "workflow_name": workflow.name,
            "source": "direct",
        },
    )

    if trigger_paths:
        await db_client.sync_triggers_for_workflow(
            workflow_id=workflow.id,
            organization_id=user.selected_organization_id,
            trigger_paths=trigger_paths,
        )

    return {
        "id": workflow.id,
        "name": workflow.name,
        "status": workflow.status,
        "created_at": workflow.created_at,
        "workflow_definition": mask_workflow_definition(workflow_definition),
        "current_definition_id": workflow.current_definition_id,
        "template_context_variables": workflow.template_context_variables,
        "call_disposition_codes": workflow.call_disposition_codes,
        "workflow_configurations": mask_workflow_configurations(
            workflow.workflow_configurations
        ),
    }


@router.post("/create/template")
async def create_workflow_from_template(
    request: CreateWorkflowTemplateRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Create a new workflow from a natural language template request.

    This endpoint:
    1. Uses mps_service_key_client to call MPS workflow API
    2. Passes organization ID (authenticated mode) or created_by (OSS mode)
    3. Creates the workflow in the database

    Args:
        request: The template creation request with call_type, use_case, and activity_description
        user: The authenticated user

    Returns:
        The created workflow

    Raises:
        HTTPException: If MPS API call fails
    """
    await account_policy.consume(
        "workflow.create", user.selected_organization_id, user=user
    )
    try:
        # Call MPS API to generate workflow using the client
        if DEPLOYMENT_MODE == "oss":
            workflow_data = await mps_service_key_client.call_workflow_api(
                call_type=request.call_type.upper(),
                use_case=request.use_case,
                activity_description=request.activity_description,
                organization_id=user.selected_organization_id,
                created_by=str(user.provider_id),
            )
        else:
            if not user.selected_organization_id:
                raise HTTPException(status_code=400, detail="No organization selected")

            workflow_data = await mps_service_key_client.call_workflow_api(
                call_type=request.call_type.upper(),
                use_case=request.use_case,
                activity_description=request.activity_description,
                organization_id=user.selected_organization_id,
            )

        # Create the workflow in our database
        # Regenerate trigger UUIDs to avoid conflicts with existing triggers
        workflow_def = regenerate_trigger_uuids(
            workflow_data.get("workflow_definition", {})
        )

        destination_errors = await validate_workflow_destinations(workflow_def)
        if destination_errors:
            raise _validation_errors_http_exception(destination_errors)
        trigger_paths = extract_trigger_paths(workflow_def) if workflow_def else []
        if trigger_paths:
            try:
                await db_client.assert_trigger_paths_available(
                    trigger_paths=trigger_paths,
                )
            except TriggerPathConflictError as e:
                raise HTTPException(status_code=409, detail=str(e))

        workflow = await db_client.create_workflow(
            name=workflow_data.get("name", f"{request.use_case} - {request.call_type}"),
            workflow_definition=workflow_def,
            user_id=user.id,
            organization_id=user.selected_organization_id,
            created_via="template",
        )

        await capture_tenant_event(
            distinct_id=str(user.provider_id),
            event=PostHogEvent.WORKFLOW_CREATED,
            organization_id=user.selected_organization_id,
            properties={
                "workflow_uuid": workflow.workflow_uuid,
                "workflow_name": workflow.name,
                "source": "template",
                "call_type": request.call_type,
                "use_case": request.use_case,
            },
        )

        if trigger_paths:
            await db_client.sync_triggers_for_workflow(
                workflow_id=workflow.id,
                organization_id=user.selected_organization_id,
                trigger_paths=trigger_paths,
            )

        return {
            "id": workflow.id,
            "name": workflow.name,
            "status": workflow.status,
            "created_at": workflow.created_at,
            "workflow_definition": mask_workflow_definition(workflow_def),
            "current_definition_id": workflow.current_definition_id,
            "template_context_variables": workflow.template_context_variables,
            "call_disposition_codes": workflow.call_disposition_codes,
            "workflow_configurations": mask_workflow_configurations(
                workflow.workflow_configurations
            ),
        }

    except HTTPException:
        raise
    except RequestError as e:
        logger.error(f"MPS API connection error: {e}")
        raise HTTPException(
            status_code=503,
            detail=(
                "Building a workflow from a use-case description requires the Dograh "
                "cloud service (Model Proxy Service), which could not be reached. "
                "Please check your network connectivity and the MPS_API_URL "
                "configuration, or build the workflow manually or with the Dograh SDK."
            ),
        )
    except HTTPStatusError as e:
        logger.error(f"MPS API error: {e}")
        raise HTTPException(
            status_code=e.response.status_code if hasattr(e, "response") else 500,
            detail=str(e),
        )
    except Exception as e:
        logger.error(f"Unexpected error creating workflow from template: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"An unexpected error occurred: {e!s}",
        )


class WorkflowSummaryResponse(BaseModel):
    id: int
    name: str


@router.get("/count")
async def get_workflow_count(
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
) -> WorkflowCountResponse:
    """Get workflow counts for the authenticated user's organization.

    This is a lightweight endpoint for checking if the user has workflows,
    useful for redirect logic without fetching full workflow data.
    """
    counts = await db_client.get_workflow_counts(
        organization_id=user.selected_organization_id
    )

    return WorkflowCountResponse(
        total=counts["total"],
        active=counts["active"],
        archived=counts["archived"],
        uncategorized=counts["uncategorized"],
    )


def _validate_status_filter(status: str | None) -> list[str]:
    """Parse and validate a workflow ``status`` query filter.

    Accepts a single value or a comma-separated list. Returns the list of
    validated status values (empty when no filter was supplied). Any value
    outside the ``workflow_status`` enum raises 422 so the request fails as a
    clean client error instead of a 500 from the Postgres enum cast.
    """
    if status is None or status == "":
        return []
    allowed = {s.value for s in WorkflowStatus}
    requested = [s.strip() for s in status.split(",")]
    invalid = sorted({s for s in requested if s not in allowed})
    if invalid:
        invalid_display = ["<empty>" if s == "" else s for s in invalid]
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid workflow status filter: {invalid_display}. "
                f"Allowed values: {sorted(allowed)}."
            ),
        )
    return requested


@router.get(
    "/fetch",
    **sdk_expose(
        method="list_workflows",
        description="List all workflows in the authenticated organization.",
    ),
)
async def get_workflows(
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    status: str | None = Query(
        None,
        description="Filter by status - can be single value (active/archived) or comma-separated (active,archived)",
    ),
) -> list[WorkflowListResponse]:
    """Get all workflows for the authenticated user's organization.

    Returns a lightweight response with only essential fields for listing.
    Use GET /workflow/fetch/{workflow_id} to get full workflow details.
    """
    statuses = _validate_status_filter(status)
    if statuses:
        # Fetch workflows for each requested status and combine the results.
        all_workflows = []
        for status_value in statuses:
            all_workflows.extend(
                await db_client.get_all_workflows_for_listing(
                    organization_id=user.selected_organization_id,
                    status=status_value,
                )
            )
        workflows = all_workflows
    else:
        # No status filter
        workflows = await db_client.get_all_workflows_for_listing(
            organization_id=user.selected_organization_id, status=None
        )

    return await _workflow_list_response(workflows)


@router.get("/listing")
async def list_agents(
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    status: Literal["active", "archived"] = "active",
    folder_id: Annotated[int | None, Query(ge=1, le=2147483647)] = None,
    uncategorized: bool = False,
    page: Annotated[int, Query(ge=1, le=2147483647)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    sort_by: Literal["created_at", "id", "name"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> list[WorkflowListResponse]:
    """List a page of agents within one section of the agent directory."""
    if folder_id is not None and uncategorized:
        raise HTTPException(status_code=422, detail="Choose a folder or uncategorized")
    workflows = await db_client.get_all_workflows_for_listing(
        organization_id=user.selected_organization_id,
        status=status,
        folder_id=folder_id,
        uncategorized=uncategorized,
        limit=limit,
        offset=(page - 1) * limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return await _workflow_list_response(workflows)


async def _workflow_list_response(workflows) -> list[WorkflowListResponse]:
    # Get run counts for all workflows in a single query
    workflow_ids = [workflow.id for workflow in workflows]
    run_counts = await db_client.get_workflow_run_counts(workflow_ids)

    return [
        WorkflowListResponse(
            id=workflow.id,
            name=workflow.name,
            status=workflow.status,
            created_at=workflow.created_at,
            total_runs=run_counts.get(workflow.id, 0),
            folder_id=workflow.folder_id,
            workflow_uuid=workflow.workflow_uuid,
        )
        for workflow in workflows
    ]


@router.get(
    "/fetch/{workflow_id}",
    **sdk_expose(
        method="get_workflow",
        description="Get a single workflow by ID (returns draft if one exists, else published).",
    ),
)
async def get_workflow(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
) -> WorkflowResponse:
    """Get a single workflow by ID.

    If a draft version exists, returns the draft content for editing.
    Otherwise returns the published version's content.
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    # Check for draft — editor should show draft content if it exists
    draft = await db_client.get_draft_version(workflow_id)

    if draft:
        workflow_def = draft.workflow_json
        workflow_configs = draft.workflow_configurations
        template_vars = draft.template_context_variables
    else:
        published = workflow.released_definition
        workflow_def = published.workflow_json
        workflow_configs = published.workflow_configurations
        template_vars = published.template_context_variables

    active_def = draft or workflow.released_definition
    created_via, builder_edited = await db_client.get_workflow_origin(
        workflow_id, organization_id=user.selected_organization_id
    )
    return {
        "id": workflow.id,
        "name": workflow.name,
        "status": workflow.status,
        "created_at": workflow.created_at,
        "workflow_definition": mask_workflow_definition(workflow_def),
        "current_definition_id": workflow.current_definition_id,
        "template_context_variables": template_vars,
        "call_disposition_codes": workflow.call_disposition_codes,
        "workflow_configurations": mask_workflow_configurations(workflow_configs),
        "version_number": active_def.version_number if active_def else None,
        "version_status": active_def.status if active_def else None,
        "draft_revision": draft_revision(draft) if draft else None,
        "workflow_uuid": workflow.workflow_uuid,
        "created_via": created_via,
        "builder_edited": builder_edited,
    }


@router.post("/{workflow_id}/prompt-preview", response_model=PromptPreviewResponse)
async def preview_workflow_prompts(
    workflow_id: int,
    request: PromptPreviewRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    context: AuthContext = Depends(get_auth_context),
):
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow not found")
    definition = (
        await db_client.get_draft_version(workflow_id) or workflow.released_definition
    )
    values, gathered = request.sample_values, None
    if request.sample_run_id is not None:
        # A real call's variables are rendered into the preview.
        ensure_permission(context, Perm.CALLS_CONTENT_READ)
        run = await db_client.get_workflow_run(
            request.sample_run_id, organization_id=user.selected_organization_id
        )
        if run is None or run.workflow_id != workflow_id:
            raise HTTPException(status_code=404, detail="Workflow run not found")
        values, gathered = run_template_context(run), run.gathered_context or {}
    try:
        return await build_prompt_preview(
            definition=definition,
            organization_id=user.selected_organization_id,
            config=request.prompt_variables,
            sample_values=values,
            gathered_values=gathered,
            workflow_definition=request.workflow_definition,
        )
    except PromptPreviewGraphError as error:
        raise HTTPException(
            status_code=422,
            detail="Complete the workflow graph before previewing prompts",
        ) from error


@router.post("/{workflow_id}/prompt-replay", response_model=PromptReplayResponse)
async def replay_workflow_prompts(
    workflow_id: int,
    request: PromptReplayRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ, Perm.CALLS_CONTENT_READ)),
):
    from api.services.workflow.prompt_replay import compare_recent_prompts

    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow not found")
    definition = (
        await db_client.get_draft_version(workflow_id) or workflow.released_definition
    )
    try:
        return await compare_recent_prompts(
            organization_id=user.selected_organization_id,
            workflow_id=workflow_id,
            definition=definition,
            config=request.prompt_variables,
            limit=request.limit,
            max_turns=request.max_turns,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


class WorkflowVersionSummaryResponse(BaseModel):
    id: int
    version_number: int | None
    status: str
    published_at: datetime | None


@router.get("/{workflow_id}/version-summaries")
async def get_workflow_version_summaries(
    workflow_id: int, user: UserModel = Depends(require(Perm.WORKFLOWS_READ))
) -> list[WorkflowVersionSummaryResponse]:
    workflow_name = await db_client.get_workflow_name(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow_name is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return await db_client.get_workflow_version_summaries(
        workflow_id, user.selected_organization_id
    )


@router.get("/{workflow_id}/versions")
async def get_workflow_versions(
    workflow_id: int,
    limit: int | None = Query(None, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    version_number: Annotated[int | None, Query(ge=1)] = None,
    status: Literal["draft", "published", "archived"] | None = None,
) -> list[WorkflowVersionResponse]:
    """List versions for a workflow, newest first.

    Pass `limit`/`offset` to page through long histories. With no `limit`,
    returns every version (legacy behavior). Filter by `version_number` to
    open an exact version, or by `status=published` for the latest release.
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    versions = await db_client.get_workflow_versions(
        workflow_id,
        limit=limit,
        offset=offset,
        version_number=version_number,
        status=status,
    )
    return [
        WorkflowVersionResponse(
            id=v.id,
            draft_revision=draft_revision(v) if v.status == "draft" else None,
            version_number=v.version_number,
            status=v.status,
            created_at=v.created_at,
            published_at=v.published_at,
            version_name=(v.extra_metadata or {}).get("version_name"),
            change_description=(v.extra_metadata or {}).get("change_description"),
            workflow_json=mask_workflow_definition(v.workflow_json),
            workflow_configurations=mask_workflow_configurations(
                v.workflow_configurations
            ),
            template_context_variables=v.template_context_variables,
        )
        for v in versions
        if v.version_number is not None
    ]


@router.patch("/{workflow_id}/versions/{definition_id}/metadata")
async def update_workflow_version_metadata(
    workflow_id: int,
    definition_id: int,
    request: UpdateWorkflowVersionMetadataRequest,
    user: Annotated[UserModel, Depends(require(Perm.WORKFLOWS_WRITE))],
) -> WorkflowVersionMetadataResponse:
    """Edit release notes on a published or archived version without republishing."""
    version = await db_client.update_workflow_version_metadata(
        workflow_id=workflow_id,
        definition_id=definition_id,
        organization_id=user.selected_organization_id,
        updates=request.model_dump(exclude_unset=True),
    )
    if version is None:
        raise HTTPException(status_code=404, detail="Published version not found")
    metadata = version.extra_metadata or {}
    return WorkflowVersionMetadataResponse(
        id=version.id,
        version_name=metadata.get("version_name"),
        change_description=metadata.get("change_description"),
    )


@router.post("/{workflow_id}/publish")
async def publish_workflow(
    workflow_id: int,
    request: PublishWorkflowRequest | None = None,
    user: UserModel = Depends(require(Perm.WORKFLOWS_PUBLISH)),
    background_tasks: BackgroundTasks = None,
):
    """Publish the current draft version of a workflow.

    Drafts are allowed to be incomplete (so the editor can save mid-edit),
    but a published version is what runtime executes — so this is the gate
    where the full DTO + graph + trigger-conflict checks must pass.
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    draft = await db_client.get_draft_version(workflow_id)
    if draft is None:
        if request and request.expected_draft_revision is not None:
            raise HTTPException(
                409, "This draft is no longer available. Reload the editor."
            )
        raise HTTPException(status_code=400, detail="No draft to publish")

    model_override = (draft.workflow_configurations or {}).get(
        "model_configuration_override"
    )
    if model_override is not None:
        from api.services.configuration.model_connections import (
            resolve_model_configuration,
        )

        await resolve_model_configuration(
            user.selected_organization_id, workflow_override=model_override
        )

    errors = await _validate_workflow_definition(
        draft.workflow_json,
        organization_id=user.selected_organization_id,
        exclude_workflow_id=workflow_id,
    )
    if errors:
        raise _validation_errors_http_exception(errors)

    try:
        published = await db_client.publish_workflow_draft(
            workflow_id,
            version_name=request.version_name if request else None,
            change_description=request.change_description if request else None,
            expected_draft_revision=(
                request.expected_draft_revision if request else None
            ),
        )
    except DraftChangedError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    created_via, builder_edited = await db_client.get_workflow_origin(
        workflow.id, organization_id=user.selected_organization_id
    )
    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.WORKFLOW_PUBLISHED,
        organization_id=user.selected_organization_id,
        properties={
            "workflow_uuid": workflow.workflow_uuid,
            "version_number": published.version_number,
            "workflow_origin": created_via,
            "builder_edited": builder_edited,
        },
    )

    if background_tasks is not None:
        background_tasks.add_task(
            prewarm_published_prompts,
            organization_id=user.selected_organization_id,
            workflow_id=workflow_id,
            definition=published,
        )

    return {
        "id": published.id,
        "version_number": published.version_number,
        "status": published.status,
        "published_at": published.published_at,
        "version_name": (published.extra_metadata or {}).get("version_name"),
        "change_description": (published.extra_metadata or {}).get(
            "change_description"
        ),
    }


@router.post("/{workflow_id}/create-draft")
async def create_workflow_draft(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowVersionResponse:
    """Create a draft version from the current published version.

    If a draft already exists, returns the existing draft.
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    draft = await db_client.save_workflow_draft(workflow_id)
    return WorkflowVersionResponse(
        id=draft.id,
        draft_revision=draft_revision(draft),
        version_number=draft.version_number,
        status=draft.status,
        created_at=draft.created_at,
        published_at=draft.published_at,
        version_name=(draft.extra_metadata or {}).get("version_name"),
        change_description=(draft.extra_metadata or {}).get("change_description"),
        workflow_json=mask_workflow_definition(draft.workflow_json),
        workflow_configurations=mask_workflow_configurations(
            draft.workflow_configurations
        ),
        template_context_variables=draft.template_context_variables,
    )


@router.get("/summary")
async def get_workflows_summary(
    user: UserModel = Depends(require(Perm.WORKFLOWS_READ)),
    status: str | None = Query(
        None,
        description="Filter by status (e.g. 'active' or 'archived'). Omit to return all.",
    ),
) -> list[WorkflowSummaryResponse]:
    """Get minimal workflow information (id and name only) for all workflows"""
    statuses = _validate_status_filter(status)
    if statuses:
        workflows = []
        for status_value in statuses:
            workflows.extend(
                await db_client.get_all_workflows(
                    organization_id=user.selected_organization_id,
                    status=status_value,
                )
            )
    else:
        workflows = await db_client.get_all_workflows(
            organization_id=user.selected_organization_id, status=None
        )
    return [
        WorkflowSummaryResponse(id=workflow.id, name=workflow.name)
        for workflow in workflows
    ]


@router.put("/{workflow_id}/status")
async def update_workflow_status(
    workflow_id: int,
    request: UpdateWorkflowStatusRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Update the status of a workflow (e.g., archive/unarchive).

    Args:
        workflow_id: The ID of the workflow to update
        request: The status update request

    Returns:
        The updated workflow
    """
    if hosted() and request.status == "active":
        existing = await db_client.get_workflow(
            workflow_id, organization_id=user.selected_organization_id
        )
        if not existing:
            raise HTTPException(404, "Workflow not found")
        errors = await validate_workflow_destinations(
            existing.released_definition.workflow_json
        )
        if errors:
            raise _validation_errors_http_exception(errors)
    try:
        workflow = await db_client.update_workflow_status(
            workflow_id=workflow_id,
            status=request.status,
            organization_id=user.selected_organization_id,
        )
        run_count = await db_client.get_workflow_run_count(workflow.id)
        return {
            "id": workflow.id,
            "name": workflow.name,
            "status": workflow.status,
            "created_at": workflow.created_at,
            "workflow_definition": mask_workflow_definition(
                workflow.released_definition.workflow_json
            ),
            "current_definition_id": workflow.current_definition_id,
            "template_context_variables": workflow.template_context_variables,
            "call_disposition_codes": workflow.call_disposition_codes,
            "workflow_configurations": mask_workflow_configurations(
                workflow.workflow_configurations
            ),
            "total_runs": run_count,
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/{workflow_id}/folder")
async def move_workflow_to_folder(
    workflow_id: int,
    request: MoveWorkflowToFolderRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowListResponse:
    """Move a workflow into a folder, or to "Uncategorized" (folder_id=null).

    Validates that the target folder belongs to the caller's organization —
    the FK alone proves the folder exists, not that the caller may use it.
    """
    # Validate target folder ownership (tenant isolation) unless un-filing.
    if request.folder_id is not None:
        folder = await db_client.get_folder(
            request.folder_id, organization_id=user.selected_organization_id
        )
        if folder is None:
            raise HTTPException(
                status_code=404,
                detail=f"Folder with id {request.folder_id} not found",
            )

    try:
        workflow = await db_client.move_workflow_to_folder(
            workflow_id=workflow_id,
            folder_id=request.folder_id,
            organization_id=user.selected_organization_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    run_count = await db_client.get_workflow_run_count(workflow.id)
    return WorkflowListResponse(
        id=workflow.id,
        name=workflow.name,
        status=workflow.status,
        created_at=workflow.created_at,
        total_runs=run_count,
        folder_id=workflow.folder_id,
    )


@router.put(
    "/{workflow_id}",
    **sdk_expose(
        method="update_workflow",
        description="Update a workflow's name and/or definition. Saves as a new draft.",
    ),
)
async def update_workflow(
    workflow_id: int,
    request: UpdateWorkflowRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Update an existing workflow.

    Args:
        workflow_id: The ID of the workflow to update
        request: The update request containing the new name and workflow definition

    Returns:
        The updated workflow

    Raises:
        HTTPException: If the workflow is not found or if there's a database error
    """
    try:
        # Strip UI runtime-only fields (invalid, validationMessage, etc.) from
        # node.data / edge.data before anything touches the DB — the UI sends
        # nodes wholesale from the React Flow store, which carries those.
        workflow_definition = sanitize_workflow_definition(request.workflow_definition)
        # Mint trigger_path for any trigger node that ships without one. The
        # response echoes workflow_definition so the client picks up the new
        # UUID without a refetch.
        workflow_definition = ensure_trigger_paths(workflow_definition)
        trigger_path_issues = validate_trigger_paths(workflow_definition)
        if trigger_path_issues:
            raise _trigger_path_validation_http_exception(trigger_path_issues)
        instance_errors = _node_instance_validation_errors(workflow_definition)
        if instance_errors:
            raise _validation_errors_http_exception(instance_errors, status_code=409)
        transition_errors = _transition_tool_name_validation_errors(workflow_definition)
        if transition_errors:
            raise _validation_errors_http_exception(transition_errors, status_code=409)
        tool_name_errors = await validate_workflow_tool_name_collisions(
            workflow_definition,
            user.selected_organization_id,
        )
        if tool_name_errors:
            raise _validation_errors_http_exception(
                tool_name_errors,
                status_code=409,
            )
        jinja_errors = validate_workflow_jinja_templates(workflow_definition)
        if jinja_errors:
            raise _validation_errors_http_exception(
                jinja_errors,
                status_code=422,
            )
        if workflow_definition:
            existing_workflow = await db_client.get_workflow(
                workflow_id, organization_id=user.selected_organization_id
            )
            if existing_workflow:
                # Merge against what the user was editing (draft or published)
                existing_draft = await db_client.get_draft_version(workflow_id)
                existing_def = (
                    existing_draft.workflow_json
                    if existing_draft
                    else existing_workflow.released_definition.workflow_json
                )
                workflow_definition = merge_workflow_api_keys(
                    workflow_definition,
                    existing_def,
                )

        destination_errors = await validate_workflow_destinations(workflow_definition)
        if destination_errors:
            raise _validation_errors_http_exception(destination_errors, status_code=409)

        # exclude_unset keeps stored configs sparse: keys the request didn't
        # send stay absent so runtime defaults keep applying to them.
        workflow_configurations = (
            request.workflow_configurations.model_dump(mode="json", exclude_unset=True)
            if request.workflow_configurations is not None
            else None
        )
        try:
            workflow_configurations = await apply_external_pbx_mapping_policy(
                workflow_configurations,
                workflow_id=workflow_id,
                organization_id=user.selected_organization_id,
            )
        except WorkflowConfigurationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ExternalPBXConfigurationDisabledError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if workflow_configurations:
            # Older clients may echo retired, credential-bearing audit fields.
            workflow_configurations.pop(
                WORKFLOW_MODEL_CONFIGURATION_V2_OVERRIDE_KEY, None
            )
            workflow_configurations.pop("model_overrides", None)
            workflow_configurations.pop("model_configuration_review_required", None)
            if workflow_configurations.get("model_configuration_override") is not None:
                from api.services.configuration.model_connections import (
                    resolve_model_configuration,
                )

                await resolve_model_configuration(
                    user.selected_organization_id,
                    workflow_override=workflow_configurations[
                        "model_configuration_override"
                    ],
                )

        # Reject upfront if any new trigger path collides with another
        # workflow's trigger — keeps the workflow record from
        # being updated when the trigger sync would fail.
        if workflow_definition:
            new_trigger_paths = extract_trigger_paths(workflow_definition)
            if new_trigger_paths:
                try:
                    await db_client.assert_trigger_paths_available(
                        trigger_paths=new_trigger_paths,
                        exclude_workflow_id=workflow_id,
                    )
                except TriggerPathConflictError as e:
                    raise _trigger_conflict_http_exception(
                        workflow_definition, e.trigger_paths
                    )

        workflow = await db_client.update_workflow(
            workflow_id=workflow_id,
            name=request.name,
            workflow_definition=workflow_definition,
            template_context_variables=request.template_context_variables,
            workflow_configurations=workflow_configurations,
            organization_id=user.selected_organization_id,
        )

        # Sync agent triggers if workflow definition was updated
        if workflow_definition:
            trigger_paths = extract_trigger_paths(workflow_definition)
            await db_client.sync_triggers_for_workflow(
                workflow_id=workflow.id,
                organization_id=user.selected_organization_id,
                trigger_paths=trigger_paths,
            )

        # Return draft content if one exists (save creates a draft)
        draft = await db_client.get_draft_version(workflow_id)
        if draft:
            workflow_def = draft.workflow_json
            workflow_configs = draft.workflow_configurations
            template_vars = draft.template_context_variables
        else:
            published = workflow.released_definition
            workflow_def = published.workflow_json
            workflow_configs = published.workflow_configurations
            template_vars = published.template_context_variables

        # Include version info from the active definition (draft or published)
        active_def = draft or workflow.released_definition
        return {
            "id": workflow.id,
            "name": workflow.name,
            "status": workflow.status,
            "created_at": workflow.created_at,
            "workflow_definition": mask_workflow_definition(workflow_def),
            "current_definition_id": workflow.current_definition_id,
            "template_context_variables": template_vars,
            "call_disposition_codes": workflow.call_disposition_codes,
            "workflow_configurations": mask_workflow_configurations(workflow_configs),
            "version_number": active_def.version_number if active_def else None,
            "version_status": active_def.status if active_def else None,
            "draft_revision": draft_revision(draft) if draft else None,
        }
    except HTTPException:
        raise
    except BlockedOutboundDestination as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{workflow_id}/duplicate")
async def duplicate_workflow_endpoint(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """Duplicate a workflow including its definition, configuration, recordings, and triggers."""
    try:
        workflow = await duplicate_workflow(
            actor=user,
            workflow_id=workflow_id,
            organization_id=user.selected_organization_id,
            user_id=user.id,
        )

        await capture_tenant_event(
            distinct_id=str(user.provider_id),
            event=PostHogEvent.WORKFLOW_DUPLICATED,
            organization_id=user.selected_organization_id,
            properties={
                "workflow_uuid": workflow.workflow_uuid,
                "workflow_name": workflow.name,
            },
        )

        return {
            "id": workflow.id,
            "name": workflow.name,
            "status": workflow.status,
            "created_at": workflow.created_at,
            "workflow_definition": mask_workflow_definition(
                workflow.released_definition.workflow_json
            ),
            "current_definition_id": workflow.current_definition_id,
            "template_context_variables": workflow.template_context_variables,
            "call_disposition_codes": workflow.call_disposition_codes,
            "workflow_configurations": mask_workflow_configurations(
                workflow.workflow_configurations
            ),
        }
    except WorkflowDestinationError as e:
        raise _validation_errors_http_exception(e.errors) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error duplicating workflow {workflow_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{workflow_id}/runs")
async def create_workflow_run(
    workflow_id: int,
    request: CreateWorkflowRunRequest,
    user: UserModel = Depends(require(Perm.CALLS_CREATE)),
) -> CreateWorkflowRunResponse:
    """
    Create a new workflow run when the user decides to execute the workflow via chat or voice

    Args:
        workflow_id: The ID of the workflow to run
        request: The create workflow run request
        user: The user to create the workflow run for
    """
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")

    run_inputs = await prepare_workflow_run_inputs(
        db_client,
        workflow,
        use_draft=True,
        include_template_context=True,
    )

    initial_context = dict(run_inputs.initial_context or {})
    call_type = CallType.OUTBOUND
    if request.mode == WorkflowRunMode.SMALLWEBRTC.value:
        configured_direction = initial_context.get("direction")
        normalized_direction = (
            configured_direction.strip().lower()
            if isinstance(configured_direction, str)
            else None
        )
        # Browser voice tests are inbound by default. A workflow author can set
        # the template-context variable `direction=outbound` to test that path.
        call_type = (
            CallType.OUTBOUND
            if normalized_direction == CallType.OUTBOUND.value
            else CallType.INBOUND
        )
        initial_context["direction"] = call_type.value

    run = await db_client.create_workflow_run(
        request.name,
        workflow_id,
        request.mode,
        user.id,
        call_type=call_type,
        organization_id=user.selected_organization_id,
        definition_id=run_inputs.definition_id,
        use_draft=run_inputs.use_draft,
        initial_context=initial_context,
    )
    return {
        "id": run.id,
        "workflow_id": run.workflow_id,
        "name": run.name,
        "mode": run.mode,
        "created_at": run.created_at,
        "definition_id": run.definition_id,
        "initial_context": run.initial_context,
        "gathered_context": run.gathered_context,
    }


@router.get("/{workflow_id}/runs/{run_id}")
async def get_workflow_run(
    workflow_id: int,
    run_id: int,
    user: UserModel = Depends(require(Perm.CALLS_READ)),
    context: AuthContext = Depends(get_auth_context),
) -> WorkflowRunResponseSchema:
    run = await db_client.get_workflow_run(
        run_id, organization_id=user.selected_organization_id
    )
    if not run or run.workflow_id != workflow_id:
        raise HTTPException(status_code=404, detail="Workflow run not found")

    await record_runs(user, context, [run])
    public_access_token = run.public_access_token
    user_recording_url = get_recording_storage_key(run.extra, "user")
    bot_recording_url = get_recording_storage_key(run.extra, "bot")
    has_user_recording = has_recording_track(run.extra, "user")
    has_bot_recording = has_recording_track(run.extra, "bot")
    if (
        context.can_read_call_content
        and (
            run.transcript_url
            or run.recording_url
            or has_user_recording
            or has_bot_recording
        )
        and not public_access_token
    ):
        public_access_token = await db_client.ensure_public_access_token(run.id)

    payload = {
        "id": run.id,
        "workflow_id": run.workflow_id,
        "name": run.name,
        "mode": run.mode,
        "is_completed": run.is_completed,
        "transcript_url": run.transcript_url,
        "recording_url": run.recording_url,
        "user_recording_url": user_recording_url,
        "bot_recording_url": bot_recording_url,
        "transcript_public_url": artifact_url(public_access_token, "transcript"),
        "recording_public_url": artifact_url(public_access_token, "recording"),
        "user_recording_public_url": (
            artifact_url(public_access_token, "user_recording")
            if has_user_recording
            else None
        ),
        "bot_recording_public_url": (
            artifact_url(public_access_token, "bot_recording")
            if has_bot_recording
            else None
        ),
        "public_access_token": public_access_token,
        "cost_info": format_public_cost_info(run.cost_info, run.usage_info),
        "usage_info": format_public_usage_info(run.usage_info),
        "created_at": run.created_at,
        "definition_id": run.definition_id,
        "initial_context": run.initial_context,
        "gathered_context": run.gathered_context,
        "call_type": run.call_type,
        "logs": run.logs,
        "annotations": run.annotations,
    }
    return await redact_run(payload, context)


class WorkflowRunsResponse(BaseModel):
    runs: list[WorkflowRunResponseSchema]
    total_count: int
    page: int
    limit: int
    total_pages: int
    applied_filters: list[dict] | None = None


@router.get("/{workflow_id}/runs")
async def get_workflow_runs(
    workflow_id: int,
    page: int = Query(1, ge=1, description="Page number (starts from 1)"),
    limit: int = Query(50, ge=1, le=100, description="Number of items per page"),
    filters: str | None = Query(None, description="JSON-encoded filter criteria"),
    sort_by: str | None = Query(
        None, description="Field to sort by (e.g., 'duration', 'created_at')"
    ),
    sort_order: str | None = Query("desc", description="Sort order ('asc' or 'desc')"),
    user: UserModel = Depends(require(Perm.CALLS_READ)),
    context: AuthContext = Depends(get_auth_context),
) -> WorkflowRunsResponse:
    """
    Get workflow runs with optional filtering and sorting.

    Filters should be provided as a JSON-encoded array of filter criteria.
    Example: [{"attribute": "dateRange", "value": {"from": "2024-01-01", "to": "2024-01-31"}}]
    """
    offset = (page - 1) * limit

    # Parse filters if provided
    filter_criteria = []
    if filters:
        try:
            filter_criteria = json.loads(filters)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid filter format")

        # Restrict allowed filter attributes for regular users
        allowed_attributes = {
            "dateRange",
            "dispositionCode",
            "duration",
            "status",
            "tokenUsage",
        }
        for filter_item in filter_criteria:
            attribute = filter_item.get("attribute")
            if attribute and attribute not in allowed_attributes:
                raise HTTPException(
                    status_code=403, detail=f"Invalid attribute '{attribute}'"
                )

    runs, total_count = await db_client.get_workflow_runs_by_workflow_id(
        workflow_id,
        organization_id=user.selected_organization_id,
        limit=limit,
        offset=offset,
        filters=filter_criteria if filter_criteria else None,
        sort_by=sort_by,
        sort_order=sort_order,
    )

    total_pages = (total_count + limit - 1) // limit

    await record_runs(user, context, runs)
    return WorkflowRunsResponse(
        runs=await redact_runs(runs, context),
        total_count=total_count,
        page=page,
        limit=limit,
        total_pages=total_pages,
        applied_filters=filter_criteria if filter_criteria else None,
    )


@router.get("/{workflow_id}/report")
async def download_workflow_report(
    workflow_id: int,
    user: UserModel = Depends(require(Perm.CALLS_CONTENT_READ)),
    start_date: datetime | None = Query(
        None, description="Filter runs created on or after this datetime (ISO 8601)"
    ),
    end_date: datetime | None = Query(
        None, description="Filter runs created on or before this datetime (ISO 8601)"
    ),
) -> StreamingResponse:
    """Download a CSV report of completed runs for a workflow."""
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=user.selected_organization_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow with id {workflow_id} not found"
        )

    await record_access(user, "workflow", [workflow_id], action="export")
    output, filename = await generate_workflow_report_csv(
        workflow_id, start_date=start_date, end_date=end_date
    )

    return StreamingResponse(
        output,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/templates")
async def get_workflow_templates() -> list[WorkflowTemplateResponse]:
    """
    Get all available workflow templates.

    Returns:
        List of workflow templates
    """
    template_client = WorkflowTemplateClient()
    templates = await template_client.get_all_workflow_templates()

    return [
        {
            "id": template.id,
            "template_name": template.template_name,
            "template_description": template.template_description,
            "template_json": template.template_json,
            "created_at": template.created_at,
        }
        for template in templates
    ]


@router.post("/templates/duplicate")
async def duplicate_workflow_template(
    request: DuplicateTemplateRequest,
    user: UserModel = Depends(require(Perm.WORKFLOWS_WRITE)),
) -> WorkflowResponse:
    """
    Duplicate a workflow template to create a new workflow for the user.

    Args:
        request: The duplicate template request
        user: The authenticated user

    Returns:
        The newly created workflow
    """
    template_client = WorkflowTemplateClient()
    template = await template_client.get_workflow_template(request.template_id)

    if not template:
        raise HTTPException(
            status_code=404,
            detail=f"Workflow template with id {request.template_id} not found",
        )

    # Create a new workflow from the template
    # Regenerate trigger UUIDs to avoid conflicts with existing triggers
    workflow_def = regenerate_trigger_uuids(template.template_json)

    destination_errors = await validate_workflow_destinations(workflow_def)
    if destination_errors:
        raise _validation_errors_http_exception(destination_errors)
    trigger_paths = extract_trigger_paths(workflow_def) if workflow_def else []
    if trigger_paths:
        try:
            await db_client.assert_trigger_paths_available(
                trigger_paths=trigger_paths,
            )
        except TriggerPathConflictError as e:
            raise HTTPException(status_code=409, detail=str(e))

    await account_policy.consume(
        "workflow.create", user.selected_organization_id, user=user
    )
    workflow = await db_client.create_workflow(
        request.workflow_name,
        workflow_def,
        user.id,
        user.selected_organization_id,
        created_via="template",
    )

    if trigger_paths:
        await db_client.sync_triggers_for_workflow(
            workflow_id=workflow.id,
            organization_id=user.selected_organization_id,
            trigger_paths=trigger_paths,
        )

    return {
        "id": workflow.id,
        "name": workflow.name,
        "status": workflow.status,
        "created_at": workflow.created_at,
        "workflow_definition": mask_workflow_definition(workflow_def),
        "current_definition_id": workflow.current_definition_id,
        "template_context_variables": workflow.template_context_variables,
        "call_disposition_codes": workflow.call_disposition_codes,
        "workflow_configurations": mask_workflow_configurations(
            workflow.workflow_configurations
        ),
    }


# ---------------------------------------------------------------------------
# Ambient Noise Upload
# ---------------------------------------------------------------------------


class AmbientNoiseUploadRequest(BaseModel):
    workflow_id: int
    filename: str
    mime_type: str = "audio/wav"
    file_size: int = Field(
        ..., gt=0, le=AMBIENT_NOISE.max_bytes, description="Max 10MB"
    )


class AmbientNoiseUploadResponse(UploadForm):
    storage_key: str
    storage_backend: str


@router.post(
    "/ambient-noise/upload-url",
    response_model=AmbientNoiseUploadResponse,
    summary="Get a signed POST form for ambient audio",
)
async def get_ambient_noise_upload_url(
    request: AmbientNoiseUploadRequest,
    user=Depends(require(Perm.WORKFLOWS_WRITE)),
):
    """Upload a custom ambient noise file with the returned POST form."""
    # Verify user owns this workflow
    workflow = await db_client.get_workflow(
        request.workflow_id, organization_id=user.selected_organization_id
    )
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")

    if not is_plain_filename(request.filename):
        raise HTTPException(400, "Invalid filename")
    sanitized = re.sub(r"[^a-zA-Z0-9._-]", "_", request.filename)
    storage_key = (
        f"ambient-noise/{user.selected_organization_id}"
        f"/{request.workflow_id}/{uuid.uuid4()}_{sanitized}"
    )

    form = await create_upload_form(
        storage_fs,
        organization_id=user.selected_organization_id,
        key=storage_key,
        content_type=request.mime_type,
        file_size=request.file_size,
    )
    return AmbientNoiseUploadResponse(
        **form.model_dump(),
        storage_key=storage_key,
        storage_backend=StorageBackend.get_current_backend().value,
    )
