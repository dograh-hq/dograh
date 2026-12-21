import hashlib
import re
import uuid
from typing import Annotated, Any, Dict, Optional, TypedDict

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from loguru import logger
from pydantic import BaseModel, Field

from api.db import db_client
from api.schemas.storage import UploadForm
from api.services import account_policy
from api.services.authz.context import (
    AuthContext,
    ensure_permission,
    get_auth_context,
    require,
)
from api.services.authz.permissions import Perm
from api.services.content_access import audit_fields
from api.services.direct_uploads import create_upload_form
from api.services.filesystem.errors import storage_error_details
from api.services.storage import get_storage_for_backend, storage_fs
from api.services.upload_limits import CAMPAIGN_CSV
from api.utils.document_keys import is_document_key
from api.utils.recording_artifacts import get_recording_storage_backend
from api.utils.run_artifact_keys import RunArtifactKey, parse_run_artifact_key
from api.utils.storage_keys import (
    CAMPAIGNS_PREFIX,
    KNOWLEDGE_BASE_PREFIX,
    download_expiration,
    is_plain_filename,
    parse_upload_key,
)


class S3SignedUrlResponse(TypedDict):
    url: str
    expires_in: int


class FileMetadataResponse(TypedDict):
    key: str
    metadata: Optional[Dict[str, Any]]


class PresignedUploadUrlRequest(BaseModel):
    file_name: str = Field(..., pattern=r".*\.csv$", description="CSV filename")
    file_size: int = Field(
        ...,
        gt=0,
        le=CAMPAIGN_CSV.max_bytes,
        description="File size in bytes (max 10MB)",
    )
    content_type: str = Field(default="text/csv", description="File content type")


class PresignedUploadUrlResponse(UploadForm):
    file_key: str


router = APIRouter(prefix="/s3", tags=["s3"])


def _permission_for_key(key: str) -> Perm:
    upload = parse_upload_key(key)
    if upload is None:
        return Perm.CALLS_CONTENT_READ
    if upload.prefix == CAMPAIGNS_PREFIX:
        return Perm.CAMPAIGNS_READ
    return Perm.WORKFLOWS_READ


def _extract_org_id_from_key(key: str) -> Optional[int]:
    """Only workspace uploads can be authorized without looking up a run."""
    upload = parse_upload_key(key)
    return upload.organization_id if upload else None


def _extract_legacy_workflow_run_id(key: str) -> Optional[int]:
    artifact = parse_run_artifact_key(key)
    return artifact.run_id if artifact and artifact.organization_id is None else None


async def _authorize_run_artifact(
    artifact: RunArtifactKey, user
) -> tuple[int, str | None]:
    """Resolve ownership from the run even for keys with an embedded org ID."""
    if user.is_superuser:
        run = await db_client.get_workflow_run_by_id(artifact.run_id)
        if not run:
            raise HTTPException(404, "Workflow run not found")
        owner = run.workflow.organization_id
    else:
        owner = user.selected_organization_id
        if not owner:
            raise HTTPException(403, "Access denied")
        run = await db_client.get_workflow_run(artifact.run_id, organization_id=owner)
        if not run:
            raise HTTPException(403, "Access denied for this workflow run")
    if artifact.organization_id is not None and artifact.organization_id != owner:
        raise HTTPException(403, "Access denied")
    backend = run.storage_backend
    if artifact.filename in ("user.wav", "bot.wav"):
        track = "user" if artifact.filename == "user.wav" else "bot"
        backend = get_recording_storage_backend(run.extra, track) or backend
    return owner, backend


@router.get(
    "/signed-url",
    response_model=S3SignedUrlResponse,
    summary="Generate a signed S3 URL",
)
async def get_signed_url(
    key: Annotated[str, Query(description="S3 object key")],
    expires_in: Annotated[int, Query(ge=1)] = 3600,
    inline: bool = False,
    storage_backend: Annotated[
        Optional[str],
        Query(
            description="Storage backend to use (e.g. 'minio', 's3'). "
            "When omitted the backend is inferred from the resource."
        ),
    ] = None,
    user=Depends(require()),
    context: AuthContext = Depends(get_auth_context),
):
    """Sign workspace uploads and workflow run artifacts.

    Call content in both layouts requires access to the owning workflow run.
    """
    audit = logger.bind(
        **audit_fields(),
        actor_user_id=user.id,
        api_key_id=getattr(user, "api_key_id", None),
        organization_id=user.selected_organization_id,
        superuser=user.is_superuser,
        object_digest=hashlib.sha256(key.encode()).hexdigest(),
    )
    upload = parse_upload_key(key)
    artifact = parse_run_artifact_key(key)
    run_id = artifact.run_id if artifact else None
    org_id = (
        artifact.organization_id
        if artifact
        else (upload.organization_id if upload else None)
    )
    try:
        if not upload and not artifact:
            raise HTTPException(400, "Invalid key format")
        if not user.is_superuser:
            ensure_permission(context, _permission_for_key(key))
        if artifact:
            org_id, storage_backend = await _authorize_run_artifact(artifact, user)
        elif upload:
            if not user.is_superuser and org_id != user.selected_organization_id:
                raise HTTPException(403, "Access denied")
            if upload.prefix in (CAMPAIGNS_PREFIX, KNOWLEDGE_BASE_PREFIX):
                # These uploads always use the configured bucket, including
                # the original object verification and background reads.
                storage_backend = None
            if upload.prefix == KNOWLEDGE_BASE_PREFIX:
                document_uuid, filename = upload.parts
                if not is_document_key(key, org_id, document_uuid, filename):
                    raise HTTPException(400, "Invalid document key")
                document = await db_client.get_document_by_uuid(document_uuid, org_id)
                if (
                    not document
                    or document.filename != filename
                    or (document.custom_metadata or {}).get("s3_key") != key
                ):
                    raise HTTPException(404, "Document not found")
    except HTTPException as exc:
        audit.bind(
            security_event="storage_key_refused",
            workflow_run_id=run_id,
            requested_organization_id=org_id,
            status_code=exc.status_code,
        ).warning("Storage key refused")
        raise

    if not user.is_superuser:
        await account_policy.consume("signed_download", org_id, user=user)
    expires_in = download_expiration(expires_in)
    try:
        storage = (
            get_storage_for_backend(storage_backend) if storage_backend else storage_fs
        )
        url = await storage.aget_signed_url(
            key, expiration=expires_in, force_inline=inline
        )
        if not url:
            raise HTTPException(status_code=500, detail="Failed to generate signed URL")

        audit.bind(
            security_event="signed_url_issued",
            workflow_run_id=run_id,
            object_organization_id=org_id,
            expires_in=expires_in,
        ).info("Issued storage download URL")
        return {"url": url, "expires_in": expires_in}
    except (ClientError, ValueError):
        audit.error("Error generating signed URL")
        raise HTTPException(
            status_code=500, detail="Failed to generate signed URL"
        ) from None


@router.get(
    "/file-metadata",
    response_model=FileMetadataResponse,
    summary="Get file metadata for debugging",
)
async def get_file_metadata(
    key: Annotated[str, Query(description="S3 object key")],
    user=Depends(require(Perm.CALLS_CONTENT_READ)),
):
    """Get metadata for a call artifact in either supported layout."""
    artifact = parse_run_artifact_key(key)
    if artifact is None:
        raise HTTPException(400, "Invalid key format")
    _, backend = await _authorize_run_artifact(artifact, user)
    try:
        storage = get_storage_for_backend(backend) if backend else storage_fs
        metadata = await storage.aget_file_metadata(key)
        return {"key": key, "metadata": metadata}
    except Exception as exc:
        logger.error(
            "Error getting file metadata for run {} ({})",
            artifact.run_id,
            storage_error_details(exc),
        )
        raise HTTPException(
            status_code=500, detail="Failed to get file metadata"
        ) from None


@router.post(
    "/presigned-upload-url",
    response_model=PresignedUploadUrlResponse,
    summary="Get a signed POST form for a campaign CSV",
)
async def get_presigned_upload_url(
    request: PresignedUploadUrlRequest,
    user=Depends(require(Perm.CAMPAIGNS_WRITE)),
):
    """POST the signed fields followed by the CSV file to upload_url.

    Use file_key as the campaign source_id after storage accepts the upload.
    """
    if not is_plain_filename(request.file_name):
        raise HTTPException(400, "Invalid filename")
    sanitized_name = re.sub(r"[^a-zA-Z0-9._-]", "_", request.file_name)
    org_id = user.selected_organization_id
    upload_id = uuid.uuid4()
    file_key = f"campaigns/{org_id}/{upload_id}_{sanitized_name}"
    form = await create_upload_form(
        storage_fs,
        organization_id=org_id,
        key=file_key,
        content_type=request.content_type,
        file_size=request.file_size,
    )
    # The UUID is the traceable part of file_key. Keep customer filenames
    # and signed fields out of the audit log.
    logger.info(
        "Signed CSV upload {} for user {} in organization {}",
        upload_id,
        user.id,
        org_id,
    )
    return PresignedUploadUrlResponse(**form.model_dump(), file_key=file_key)
