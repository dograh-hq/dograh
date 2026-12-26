"""MCP tools for sampling call history and fetching transcripts.

Used by the review-calls skill in the agent-loop plugin to pull real
call data without direct database or storage access from the LLM.
"""

from fastapi import HTTPException
from loguru import logger

from api.db import db_client
from api.mcp_server.auth import authenticate_mcp_request
from api.mcp_server.tools._call_views import (
    call_error,
    parse_call_type,
    parse_since,
    require_organization,
)
from api.mcp_server.tracing import traced_tool
from api.services.authz.permissions import Perm
from api.services.content_access import record_access
from api.services.workflow_run_artifacts import (
    InvalidTranscriptReference,
    TranscriptDownloadError,
    download_run_transcript_text,
)


@traced_tool(sensitive=True)
async def list_calls(
    workflow_id: int,
    limit: int = 10,
    min_duration_seconds: float = 30.0,
    disposition: str | None = None,
    failed_only: bool = False,
    since: str | None = None,
    call_type: str | None = None,
) -> list[dict]:
    """List completed voice calls for a workflow, newest first.

    Returns id, call_type, duration_seconds, disposition, created_at, error
    and agent_version for each call. The id is the call identifier — pass it
    straight to get_call or get_call_transcript, and it doubles as the Axiom
    `extra.run_id` correlator. `error` is a one-line reason when the call
    failed or was rejected, else null. `agent_version` is the version number
    of the agent the call ran with, else null. Excludes text-chat sessions and
    incomplete runs.

    Args:
        workflow_id: The workflow (agent) ID to query.
        limit: Maximum number of calls to return (default 10, max 100).
        min_duration_seconds: Exclude calls shorter than this (default 30s).
            Runs with no recorded duration are also excluded whenever this
            is > 0; pass 0 to include all calls regardless of duration.
            A rejected call has zero duration, so pass 0 to see those.
        disposition: Filter to a specific mapped_call_disposition value,
            e.g. "connected" or "no_answer". Omit to return all dispositions.
        failed_only: Only calls that failed or were rejected. Ignores
            min_duration_seconds, because such calls are usually zero-length.
        since: Only calls created at or after this ISO date or datetime,
            e.g. "2026-01-31" or "2026-01-31T09:00:00Z" (UTC when no offset).
        call_type: "inbound" or "outbound". Omit for both.
    """
    user = await authenticate_mcp_request(Perm.CALLS_READ)
    organization_id = require_organization(user)

    limit = max(1, min(limit, 100))

    runs = await db_client.list_voice_runs_for_workflow(
        workflow_id=workflow_id,
        organization_id=organization_id,
        limit=limit,
        # A rejected call is recorded with zero duration, so a duration floor
        # would hide exactly the calls `failed_only` asks for.
        min_duration_seconds=0 if failed_only else min_duration_seconds,
        disposition_filter=disposition,
        failed_only=failed_only,
        since=parse_since(since),
        call_type=parse_call_type(call_type),
    )

    return [
        {
            "id": r["id"],
            "call_type": r["call_type"],
            "duration_seconds": r["duration_seconds"],
            "disposition": r["disposition"],
            "created_at": r["created_at"],
            "error": call_error(r),
            "agent_version": r["agent_version"],
        }
        for r in runs
    ]


@traced_tool(sensitive=True)
async def get_call_transcript(call_id: int, workflow_id: int | None = None) -> str:
    """Fetch the speaker-labeled transcript for a single call.

    Returns the transcript as a plain-text string. Returns an empty string
    only when no transcript was ever recorded for this call (no stored
    transcript file). A storage/download failure raises an error instead,
    so callers can tell "no transcript" apart from "couldn't fetch it".

    Args:
        call_id: The call id from list_calls (the run's integer PK).
        workflow_id: Optional agent id. When given, the call must belong to
            this agent or the result is a 404.
    """
    user = await authenticate_mcp_request(Perm.CALLS_CONTENT_READ)
    organization_id = require_organization(user)

    run = await db_client.get_workflow_run(
        run_id=call_id,
        organization_id=organization_id,
    )
    if not run:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")
    if workflow_id is not None and run.workflow_id != workflow_id:
        raise HTTPException(
            status_code=404, detail=f"Call {call_id} not found for this agent"
        )

    await record_access(user, "call_transcript", [call_id])
    try:
        return await download_run_transcript_text(
            workflow_run_id=call_id,
            organization_id=organization_id,
            transcript_url=run.transcript_url,
            storage_backend=run.storage_backend,
        )
    except InvalidTranscriptReference:
        logger.warning("Invalid transcript reference for call {}", call_id)
        raise HTTPException(404, "Transcript not found") from None
    except ValueError:
        logger.error(
            f"get_call_transcript: unknown storage backend "
            f"'{run.storage_backend}' for call {call_id}"
        )
        raise HTTPException(status_code=500, detail="Storage configuration error")
    except TranscriptDownloadError as exc:
        logger.warning(f"get_call_transcript: {exc} (call {call_id})")
        raise HTTPException(
            status_code=502,
            detail=(
                f"Transcript exists for call {call_id} but could not be "
                f"downloaded from storage"
            ),
        )
    except Exception as exc:
        logger.error(f"get_call_transcript: error reading call {call_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to fetch transcript")
