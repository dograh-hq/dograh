"""Template variables Dograh supplies itself, grouped by where they exist.

Authors never have to provide these, so "missing variable" checks skip them:
campaign CSV column validation, and the editor's Variables view (served to
the UI through ``GET /node-types``). Each check skips only the groups that are
actually present in the calls it is about.
"""

# Set in every run's context before prompts render (voice and text).
RUN_CONTEXT_VARIABLES = frozenset({"workflow_run_id"})

# Set by campaign dispatch on every campaign call. Telephony calls also carry
# the caller and called numbers; browser test calls carry none of these.
CAMPAIGN_CONTEXT_VARIABLES = frozenset(
    {
        "campaign_id",
        "provider",
        "source_uuid",
        "caller_number",
        "called_number",
    }
)

# Filled in when rendering the Start-node pre-call fetch request. The caller
# and called numbers render empty when the call has none, as the default
# request body always did.
PRE_CALL_FETCH_VARIABLES = frozenset(
    {"agent_id", "workflow_run_id", "caller_number", "called_number"}
)

# Variables a campaign contact file never needs columns for.
CAMPAIGN_SUPPLIED_VARIABLES = RUN_CONTEXT_VARIABLES | CAMPAIGN_CONTEXT_VARIABLES
