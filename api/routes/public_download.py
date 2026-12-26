"""Public download endpoints for workflow recordings and transcripts.

These endpoints provide secure, token-based public access to workflow artifacts
without requiring authentication. Tokens are generated on-demand during
post-call processing for runs that execute integrations, QA, or campaign
reporting.
"""

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import RedirectResponse
from loguru import logger

from api.db import db_client
from api.services import account_policy
from api.services.content_access import audit_fields
from api.services.storage import get_storage_for_backend
from api.utils.recording_artifacts import (
    get_recording_storage_backend,
    get_recording_storage_key,
)
from api.utils.run_artifact_keys import parse_run_artifact_key
from api.utils.storage_keys import download_expiration

router = APIRouter(prefix="/public/download")


@router.get("/workflow/{token}/{artifact_type}")
async def download_workflow_artifact(
    token: str,
    artifact_type: str,
    inline: bool = Query(
        default=False, description="Display inline in browser instead of download"
    ),
):
    """Download a workflow recording or transcript via public access token.

    This endpoint:
    1. Validates the public access token
    2. Looks up the corresponding workflow run
    3. Generates a signed URL for the requested artifact
    4. Redirects to the signed URL

    Args:
        token: The public access token (UUID format)
        artifact_type: Type of artifact - "recording", "transcript",
            "user_recording", or "bot_recording"
        inline: If true, sets Content-Disposition to inline for browser preview

    Returns:
        RedirectResponse to the signed URL (302 redirect)

    Raises:
        HTTPException 400: If artifact type is unsupported
        HTTPException 404: If token is invalid or artifact not found
    """
    # 1. Lookup workflow run by token
    workflow_run = await db_client.get_workflow_run_by_public_token(token)
    if not workflow_run:
        logger.bind(security_event="public_download_refused").warning(
            "Invalid download token"
        )
        raise HTTPException(status_code=404, detail="Invalid or expired token")

    # 2. Get file path based on artifact type
    artifact_storage_backend = None
    if artifact_type == "recording":
        file_path = workflow_run.recording_url
    elif artifact_type == "transcript":
        file_path = workflow_run.transcript_url
    elif artifact_type == "user_recording":
        file_path = get_recording_storage_key(workflow_run.extra, "user")
        artifact_storage_backend = get_recording_storage_backend(
            workflow_run.extra, "user"
        )
    elif artifact_type == "bot_recording":
        file_path = get_recording_storage_key(workflow_run.extra, "bot")
        artifact_storage_backend = get_recording_storage_backend(
            workflow_run.extra, "bot"
        )
    else:
        logger.bind(
            security_event="public_download_refused", workflow_run_id=workflow_run.id
        ).warning("Unsupported artifact type")
        raise HTTPException(status_code=400, detail="Unsupported artifact type")

    if not file_path:
        logger.warning(
            f"Artifact not found: type={artifact_type}, workflow_run_id={workflow_run.id}"
        )
        raise HTTPException(
            status_code=404,
            detail=f"No {artifact_type} available for this workflow run",
        )

    audit = logger.bind(
        **audit_fields(),
        workflow_run_id=workflow_run.id,
        object_organization_id=workflow_run.workflow.organization_id,
        artifact_type=artifact_type,
    )
    expected_filename = {
        "recording": "mixed.wav",
        "user_recording": "user.wav",
        "bot_recording": "bot.wav",
        "transcript": "transcript.txt",
    }[artifact_type]
    artifact = parse_run_artifact_key(file_path)
    if not artifact or not artifact.matches(
        workflow_run.id, workflow_run.workflow.organization_id, expected_filename
    ):
        audit.bind(security_event="storage_key_refused").warning(
            "Unexpected call artifact key"
        )
        raise HTTPException(404, "Artifact not found")

    await account_policy.consume(
        "public_download", workflow_run.workflow.organization_id
    )
    # 3. Get storage backend for this workflow run
    try:
        storage = get_storage_for_backend(
            artifact_storage_backend or workflow_run.storage_backend
        )
    except ValueError:
        logger.error(f"Invalid storage backend: {workflow_run.storage_backend}")
        raise HTTPException(status_code=500, detail="Storage configuration error")

    # 4. Generate signed URL
    expires_in = download_expiration()
    try:
        signed_url = await storage.aget_signed_url(
            file_path=file_path,
            expiration=expires_in,
            force_inline=inline,
        )
    except Exception:
        audit.error("Failed to generate signed URL")
        raise HTTPException(
            status_code=500, detail="Failed to generate download URL"
        ) from None

    if not signed_url:
        audit.error("Storage returned no signed URL")
        raise HTTPException(status_code=500, detail="Failed to generate download URL")

    audit.bind(security_event="public_download_issued", expires_in=expires_in).info(
        "Issued call artifact download URL"
    )
    return RedirectResponse(
        url=signed_url,
        status_code=302,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
