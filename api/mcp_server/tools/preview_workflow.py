from api.mcp_server.auth import authenticate_mcp_request
from api.mcp_server.tracing import traced_tool
from api.services.authz.permissions import Perm
from api.services.workflow.builder_validation import preview_workflow_code


@traced_tool
async def preview_workflow(code: str) -> dict:
    """Validate @dograh/sdk TypeScript and return a graph preview without saving.

    Returns valid=true, name, code and workflow on success, with `warnings`
    and `rendered`: each greeting and transition speech as a caller would hear
    it, with sample values and with every variable missing. Otherwise returns
    valid=false and error/errors naming the problem; template errors also say
    what to write instead. Correct the code and retry after validation errors.
    """
    user = await authenticate_mcp_request(Perm.WORKFLOWS_READ)
    return await preview_workflow_code(code, user.selected_organization_id)
