"""API for the node-spec catalog.

Exposes the registered NodeSpecs (one per node type) so frontend renderers
and the LLM SDK can build forms / typed constructors from a single source
of truth.

Endpoints:
    GET /node-types          → list every registered NodeSpec
    GET /node-types/{name}   → single NodeSpec by name
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.db.models import UserModel
from api.sdk_expose import sdk_expose
from api.services.authz.context import require
from api.services.workflow.node_specs import (
    SPEC_VERSION,
    NodeSpec,
    all_specs,
    get_spec,
)
from api.services.workflow.template_variables import (
    PRE_CALL_FETCH_VARIABLES,
    RUN_CONTEXT_VARIABLES,
)

router = APIRouter(prefix="/node-types")


class NodeTypesResponse(BaseModel):
    spec_version: str
    node_types: list[NodeSpec]
    platform_variables: list[str] = Field(
        default_factory=list,
        description=(
            "Template variables Dograh sets in every run, test calls included "
            "(for example `workflow_run_id`), so a workflow never needs a "
            "value for them."
        ),
    )
    pre_call_fetch_variables: list[str] = Field(
        default_factory=list,
        description=(
            "Template variables Dograh fills in when rendering the Start-node "
            "pre-call fetch request (`pre_call_fetch_*` fields)."
        ),
    )


@router.get(
    "",
    response_model=NodeTypesResponse,
    **sdk_expose(
        method="list_node_types",
        description="List every registered node type with its spec. Pinned to spec_version.",
    ),
)
async def list_node_types(
    _user: UserModel = Depends(require()),
) -> NodeTypesResponse:
    """List every registered NodeSpec.

    SDK clients should pin to `spec_version` and warn if the server reports
    a higher version than what they were generated against.
    """
    return NodeTypesResponse(
        spec_version=SPEC_VERSION,
        node_types=all_specs(),
        platform_variables=sorted(RUN_CONTEXT_VARIABLES),
        pre_call_fetch_variables=sorted(PRE_CALL_FETCH_VARIABLES),
    )


@router.get(
    "/{name}",
    response_model=NodeSpec,
    **sdk_expose(
        method="get_node_type",
        description="Fetch a single node spec by name.",
    ),
)
async def get_node_type(
    name: str,
    _user: UserModel = Depends(require()),
) -> NodeSpec:
    spec = get_spec(name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Unknown node type: {name!r}")
    return spec
