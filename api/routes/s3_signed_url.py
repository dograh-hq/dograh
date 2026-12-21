import re
import uuid
from typing import Annotated, Any, Dict, Optional, TypedDict

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from loguru import logger
from pydantic import BaseModel, Field

from api.db import db_client
from api.services.authz.context import (
    AuthContext,
    ensure_permission,
    get_auth_context,
    require,
)
from api.services.authz.permissions import Perm
from api.services.filesystem.errors import storage_error_details
from api.services.storage import get_storage_for_backend, storage_fs
from api.utils.recording_artifacts import get_recording_storage_backend
from api.utils.run_artifact_keys import RunArtifactKey, parse_run_artifact_key
from api.utils.storage_keys import (
    CAMPAIGNS_PREFIX,
    KNOWLEDGE_BASE_PREFIX,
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
        ..., gt=0, le=10_485_760, description="File size in bytes (max 10MB)"
    )
    content_type: str = Field(default="text/csv", description="File content type")


class PresignedUploadUrlResponse(BaseModel):
    upload_url: str
    file_key: str
    expires_in: int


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


async def _authorize_run_artifact(artifact: RunArtifactKey, user) -> str | None:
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
    return backend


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
    upload = parse_upload_key(key)
    artifact = parse_run_artifact_key(key)
    if not upload and not artifact:
        raise HTTPException(400, "Invalid key format")
    if not user.is_superuser:
        ensure_permission(context, _permission_for_key(key))
    if artifact:
        storage_backend = await _authorize_run_artifact(artifact, user)
    elif upload:
        org_id = upload.organization_id
        if not user.is_superuser and org_id != user.selected_organization_id:
            raise HTTPException(403, "Access denied")
        if upload.prefix in (CAMPAIGNS_PREFIX, KNOWLEDGE_BASE_PREFIX):
            storage_backend = None
        if upload.prefix == KNOWLEDGE_BASE_PREFIX:
            document_uuid, filename = upload.parts
            document = await db_client.get_document_by_uuid(document_uuid, org_id)
            if (
                not document
                or document.filename != filename
                or (document.custom_metadata or {}).get("s3_key") != key
            ):
                raise HTTPException(404, "Document not found")

    try:
        storage = (
            get_storage_for_backend(storage_backend) if storage_backend else storage_fs
        )
        url = await storage.aget_signed_url(
            key, expiration=expires_in, force_inline=inline
        )
        if not url:
            raise HTTPException(status_code=500, detail="Failed to generate signed URL")

        if artifact:
            logger.info(
                "Signed call artifact for user {} run {} type {} expires in {}s",
                user.id,
                artifact.run_id,
                artifact.filename.split("/", 1)[0],
                expires_in,
            )
        elif upload:
            logger.info(
                "Signed {} download for user {} organization {} expires in {}s",
                upload.prefix,
                user.id,
                upload.organization_id,
                expires_in,
            )
        return {"url": url, "expires_in": expires_in}
    except (ClientError, ValueError) as exc:
        logger.error("Error generating signed URL ({})", storage_error_details(exc))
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
    backend = await _authorize_run_artifact(artifact, user)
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
    summary="Generate a presigned URL for direct CSV upload",
)
async def get_presigned_upload_url(
    request: PresignedUploadUrlRequest,
    user=Depends(require(Perm.CAMPAIGNS_WRITE)),
):
    """Generate a presigned PUT URL for direct CSV file upload to S3/MinIO.

    This endpoint enables browser-to-storage uploads without passing through the backend

    Access Control:
    * All authenticated users can upload CSV files scoped to their organization.
    * Files are stored with organization-scoped keys for multi-tenancy.

    Returns:
    * upload_url: Presigned URL (valid for 15 minutes) for PUT request
    * file_key: Unique storage key to use as source_id in campaign creation
    * expires_in: URL expiration time in seconds
    """

    if not is_plain_filename(request.file_name):
        raise HTTPException(400, "Invalid filename")
    sanitized_name = re.sub(r"[^a-zA-Z0-9._-]", "_", request.file_name)

    # Generate unique file key: campaigns/{org_id}/{uuid}_{filename}.csv
    file_key = (
        f"campaigns/{user.selected_organization_id}/{uuid.uuid4()}_{sanitized_name}"
    )

    try:
        # Generate presigned PUT URL using current storage backend
        upload_url = await storage_fs.aget_presigned_put_url(
            file_path=file_key,
            expiration=900,  # 15 minutes
            content_type=request.content_type,
            max_size=request.file_size,
        )

        if not upload_url:
            raise HTTPException(
                status_code=500, detail="Failed to generate presigned upload URL"
            )

        logger.info(
            f"Generated presigned upload URL for user {user.id}, org {user.selected_organization_id}, file_key: {file_key}"
        )

        return PresignedUploadUrlResponse(
            upload_url=upload_url,
            file_key=file_key,
            expires_in=900,
        )

    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to sign campaign CSV upload ({})", storage_error_details(exc)
        )
        raise HTTPException(
            status_code=500, detail="Failed to generate presigned upload URL"
        ) from None
