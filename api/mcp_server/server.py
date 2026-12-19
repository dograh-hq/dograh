from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from api.mcp_server.instructions import DOGRAH_MCP_INSTRUCTIONS
from api.mcp_server.tools.agent_settings import (
    get_agent_settings,
    list_voices_and_models,
    update_agent_settings,
)
from api.mcp_server.tools.call_debugging import get_call, get_call_stats
from api.mcp_server.tools.call_history import get_call_transcript, list_calls
from api.mcp_server.tools.catalog import (
    list_credentials,
    list_documents,
    list_recordings,
    list_tools,
)
from api.mcp_server.tools.create_workflow import create_workflow
from api.mcp_server.tools.docs_search import list_docs, read_doc, search_docs
from api.mcp_server.tools.get_workflow_code import get_workflow_code
from api.mcp_server.tools.node_types import get_node_type, list_node_types
from api.mcp_server.tools.preview_workflow import preview_workflow
from api.mcp_server.tools.save_workflow import save_workflow
from api.mcp_server.tools.telephony_status import get_telephony_status
from api.mcp_server.tools.tool_creation import create_tool
from api.mcp_server.tools.tool_edit import get_tool, update_tool
from api.mcp_server.tools.voice_prompting_guide import get_voice_prompting_guide
from api.mcp_server.tools.workflow_authoring_guide import get_workflow_authoring_guide
from api.mcp_server.tools.workflows import get_workflow, list_workflows

mcp = FastMCP("dograh", instructions=DOGRAH_MCP_INSTRUCTIONS)

for _tool in (
    create_workflow,
    create_tool,
    get_call_transcript,
    get_node_type,
    get_tool,
    get_workflow,
    get_workflow_code,
    list_calls,
    list_credentials,
    list_documents,
    list_node_types,
    list_recordings,
    list_tools,
    list_workflows,
    preview_workflow,
    save_workflow,
    update_tool,
):
    mcp.tool(_tool)

# Saves the agent's draft configuration. Repeating a call with the same
# changes leaves the same settings, and nothing outside Dograh is touched.
mcp.tool(
    update_agent_settings,
    annotations=ToolAnnotations(
        readOnlyHint=False,
        idempotentHint=True,
        destructiveHint=False,
        openWorldHint=False,
    ),
)

_GUIDE_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    idempotentHint=True,
    destructiveHint=False,
    openWorldHint=False,
)

mcp.tool(get_voice_prompting_guide, annotations=_GUIDE_TOOL_ANNOTATIONS)
mcp.tool(get_workflow_authoring_guide, annotations=_GUIDE_TOOL_ANNOTATIONS)

_DOCS_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    idempotentHint=True,
    destructiveHint=False,
    openWorldHint=False,
)

for _tool in (list_docs, read_doc, search_docs):
    mcp.tool(_tool, annotations=_DOCS_TOOL_ANNOTATIONS)

# Call debugging, telephony readiness and settings reads: they report stored
# Dograh state and change nothing.
_READ_ONLY_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    idempotentHint=True,
    destructiveHint=False,
    openWorldHint=False,
)

for _tool in (get_agent_settings, get_call, get_call_stats, get_telephony_status):
    mcp.tool(_tool, annotations=_READ_ONLY_TOOL_ANNOTATIONS)

# Voices come from the provider's own catalog, read through the
# organization's saved connection, so this one reaches outside Dograh.
mcp.tool(
    list_voices_and_models,
    annotations=ToolAnnotations(
        readOnlyHint=True,
        idempotentHint=True,
        destructiveHint=False,
        openWorldHint=True,
    ),
)
