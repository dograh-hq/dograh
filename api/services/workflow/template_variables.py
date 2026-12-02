"""Template variables Dograh supplies itself.

Workflow authors never have to provide these, so they are left out of
"missing variable" checks: campaign CSV column validation and the editor's
Variables view (served to the UI through ``GET /node-types``).
"""

# Set in every call's initial context by the runtime: campaign dispatch adds
# all five, and telephony calls carry the caller and called numbers.
SYSTEM_CONTEXT_VARIABLES = frozenset(
    {
        "campaign_id",
        "provider",
        "source_uuid",
        "caller_number",
        "called_number",
    }
)

# Added only when rendering the Start-node pre-call fetch request.
PRE_CALL_FETCH_VARIABLES = frozenset({"agent_id", "workflow_run_id"})

PLATFORM_TEMPLATE_VARIABLES = SYSTEM_CONTEXT_VARIABLES | PRE_CALL_FETCH_VARIABLES
