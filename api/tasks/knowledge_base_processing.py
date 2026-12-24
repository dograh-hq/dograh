"""ARQ background task for processing knowledge base documents.

Document conversion and chunking live in the Model Proxy Service (MPS);
this task downloads the file from S3, calls MPS, then handles the embedding
and DB writes locally.
"""

import os
import tempfile
from contextlib import aclosing

from loguru import logger

from api.db import db_client
from api.db.models import KnowledgeBaseChunkModel
from api.services.gen_ai import build_embedding_service
from api.services.knowledge_base_limits import MAX_FILE_SIZE_BYTES
from api.services.mps_service_key_client import mps_service_key_client
from api.services.storage import storage_fs
from api.utils.document_keys import document_upload_id

EMBEDDING_BATCH_SIZE = 64


async def _embed_texts_in_batches(
    embedding_service,
    texts: list[str],
    batch_size: int = EMBEDDING_BATCH_SIZE,
) -> list[list[float]]:
    """Generate embeddings in bounded batches for provider/MPS stability."""
    embeddings: list[list[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        logger.info(
            f"Generating embedding batch {start // batch_size + 1} ({len(batch)} texts)"
        )
        embeddings.extend(await embedding_service.embed_texts(batch))
    return embeddings


async def process_knowledge_base_document(
    ctx,
    document_id: int,
    s3_key: str,
    organization_id: int,
    created_by_provider_id: str,
    max_tokens: int = 128,
    retrieval_mode: str = "chunked",
):
    """Process a knowledge base document via MPS: download, call MPS, embed, store.

    Args:
        ctx: ARQ context
        document_id: Database ID of the document
        s3_key: S3 key where the file is stored
        organization_id: Organization ID
        created_by_provider_id: Uploading user's provider ID (for OSS-mode auth to MPS)
        max_tokens: Maximum number of tokens per chunk (default: 128)
        retrieval_mode: "chunked" for vector search or "full_document" for full text
    """
    # Keep the old job signature for queued jobs. Never use a queue argument
    # to choose an object or to mark a document failed before ownership is known.
    document = await db_client.get_document_by_id(
        document_id, organization_id=organization_id
    )
    if not document or document.organization_id != organization_id:
        logger.warning(f"Ignoring unowned or inactive document job {document_id}")
        return
    stored_key = (document.custom_metadata or {}).get("s3_key")
    filename = document.filename
    if (
        s3_key != stored_key
        or retrieval_mode != document.retrieval_mode
        or document.processing_status not in ("pending", "processing")
    ):
        logger.warning(f"Ignoring stale processing job for document {document_id}")
        return

    upload_id = document_upload_id(stored_key, organization_id, filename)
    if upload_id is None:
        logger.warning(
            f"Quarantining document {document_id} with invalid storage reference"
        )
        await db_client.quarantine_document(document_id, organization_id)
        return
    if upload_id != document.document_uuid:
        # Some historical imports used a different UUID for the stored
        # upload. Keep their last index, but never fetch an unbound file.
        await db_client.update_document_status(
            document_id,
            "failed",
            organization_id=organization_id,
            error_message="The upload ID differs from the document ID. Review the original file.",
        )
        return

    temp_file_path = None
    try:
        if not await db_client.update_document_status(
            document_id, "processing", organization_id=organization_id
        ):
            return

        file_extension = os.path.splitext(filename)[1] or ".bin"

        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=file_extension)
        temp_file_path = temp_file.name
        temp_file.close()

        logger.info(f"Downloading file for document {document_id}")
        download_success = await storage_fs.adownload_file(stored_key, temp_file_path)
        if not download_success:
            raise RuntimeError("Failed to download the document")
        if not os.path.exists(temp_file_path):
            raise FileNotFoundError(f"Downloaded file not found: {temp_file_path}")

        file_size = os.path.getsize(temp_file_path)
        logger.info(f"Downloaded file size: {file_size} bytes")

        if file_size > MAX_FILE_SIZE_BYTES:
            error_message = (
                f"File size ({file_size / (1024 * 1024):.1f}MB) exceeds the "
                f"maximum allowed size of {MAX_FILE_SIZE_BYTES // (1024 * 1024)}MB."
            )
            logger.warning(f"Document {document_id}: {error_message}")
            await db_client.update_document_status(
                document_id,
                "failed",
                organization_id=organization_id,
                error_message=error_message,
            )
            return

        file_hash = db_client.compute_file_hash(temp_file_path)
        mime_type = db_client.get_mime_type(temp_file_path)

        # Reject duplicates (same hash already ingested for this org).
        existing_doc = await db_client.get_document_by_hash(file_hash, organization_id)
        if existing_doc and existing_doc.id != document_id:
            error_message = (
                f"This content is identical to '{existing_doc.filename}'. "
                f"Keep only one copy of it in the knowledge base."
            )
            logger.warning(
                f"Duplicate document detected: {document_id} is duplicate of "
                f"{existing_doc.id} ({existing_doc.filename})"
            )
            await db_client.update_document_metadata(
                document_id,
                organization_id=organization_id,
                file_size_bytes=file_size,
                file_hash=file_hash,
                mime_type=mime_type,
            )
            await db_client.update_document_status(
                document_id,
                "failed",
                organization_id=organization_id,
                error_message=error_message,
                docling_metadata={
                    "duplicate_of": existing_doc.document_uuid,
                    "duplicate_filename": existing_doc.filename,
                },
            )
            return

        await db_client.update_document_metadata(
            document_id,
            organization_id=organization_id,
            file_size_bytes=file_size,
            file_hash=file_hash,
            mime_type=mime_type,
        )

        embeddings_provider = None
        embeddings_api_key = None
        embeddings_model = None
        embeddings_base_url = None
        embeddings_endpoint = None
        embeddings_api_version = None
        if retrieval_mode == "chunked":
            from api.services.configuration.ai_model_configuration import (
                apply_managed_embeddings_base_url,
                get_resolved_ai_model_configuration,
            )

            resolved_config = await get_resolved_ai_model_configuration(
                organization_id=document.organization_id,
            )
            effective_config = resolved_config.effective
            if effective_config.embeddings:
                embeddings_provider = getattr(
                    effective_config.embeddings, "provider", None
                )
                embeddings_api_key = effective_config.embeddings.api_key
                embeddings_model = effective_config.embeddings.model
                embeddings_base_url = apply_managed_embeddings_base_url(
                    provider=embeddings_provider,
                    base_url=getattr(effective_config.embeddings, "base_url", None),
                )
                embeddings_endpoint = getattr(
                    effective_config.embeddings, "endpoint", None
                )
                embeddings_api_version = getattr(
                    effective_config.embeddings, "api_version", None
                )
                logger.info(
                    f"Using user embeddings config: provider={embeddings_provider}, "
                    f"model={embeddings_model}"
                )

        logger.info(f"Delegating document processing to MPS (mode={retrieval_mode})")
        mps_response = await mps_service_key_client.process_document(
            file_path=temp_file_path,
            filename=filename,
            content_type=mime_type or "application/octet-stream",
            retrieval_mode=retrieval_mode,
            max_tokens=max_tokens,
            organization_id=document.organization_id,
            created_by=created_by_provider_id,
        )

        docling_metadata = mps_response.get("docling_metadata", {})

        if retrieval_mode == "full_document":
            full_text = mps_response.get("full_text") or ""
            await db_client.update_document_full_text(
                document_id, full_text, organization_id=organization_id
            )
            await db_client.update_document_status(
                document_id,
                "completed",
                organization_id=organization_id,
                total_chunks=0,
                docling_metadata=docling_metadata,
            )
            logger.info(
                f"Successfully processed full_document {document_id}. "
                f"Text length: {len(full_text)} chars"
            )
            return

        if not embeddings_api_key:
            error_message = (
                "API key not configured. Please set your API key in "
                "Model Configurations > Embedding to process documents."
            )
            logger.warning(f"Document {document_id}: {error_message}")
            await db_client.update_document_status(
                document_id,
                "failed",
                organization_id=organization_id,
                error_message=error_message,
            )
            return

        # Ingestion runs outside any workflow run, so resolve the MPS correlation
        # id here.
        embedding_service = await build_embedding_service(
            db_client=db_client,
            provider=embeddings_provider,
            api_key=embeddings_api_key,
            model=embeddings_model,
            base_url=embeddings_base_url,
            endpoint=embeddings_endpoint,
            api_version=embeddings_api_version,
            resolve_correlation=True,
        )

        async with aclosing(embedding_service):
            mps_chunks = mps_response.get("chunks", [])
            if not mps_chunks:
                logger.warning(f"Document {document_id}: MPS returned zero chunks")

            chunk_records = []
            chunk_texts = []
            for chunk in mps_chunks:
                contextualized = chunk.get("contextualized_text") or chunk["chunk_text"]
                chunk_records.append(
                    KnowledgeBaseChunkModel(
                        document_id=document_id,
                        organization_id=organization_id,
                        chunk_text=chunk["chunk_text"],
                        contextualized_text=contextualized,
                        chunk_index=chunk["chunk_index"],
                        chunk_metadata=chunk.get("chunk_metadata") or {},
                        embedding_model=embedding_service.get_model_id(),
                        embedding_dimension=embedding_service.get_embedding_dimension(),
                        token_count=chunk.get("token_count", 0),
                    )
                )
                chunk_texts.append(contextualized)

            logger.info(
                f"Generating embeddings for {len(chunk_texts)} chunks "
                f"using {embedding_service.get_model_id()}"
            )
            embeddings = await _embed_texts_in_batches(embedding_service, chunk_texts)
        if len(embeddings) != len(chunk_records):
            raise ValueError(
                "Embedding count mismatch: "
                f"expected {len(chunk_records)}, got {len(embeddings)}"
            )
        for chunk_record, embedding in zip(chunk_records, embeddings):
            chunk_record.embedding = embedding

        logger.info("Storing chunks in database")
        await db_client.replace_chunks_for_document(
            document_id=document_id,
            organization_id=organization_id,
            chunks=chunk_records,
        )

        await db_client.update_document_status(
            document_id,
            "completed",
            organization_id=organization_id,
            total_chunks=len(chunk_records),
            docling_metadata=docling_metadata,
        )

        logger.info(
            f"Successfully processed knowledge base document {document_id}. "
            f"Total chunks: {len(chunk_records)}"
        )

    except Exception as e:
        logger.exception(
            "Error processing knowledge base document {}: {}", document_id, e
        )
        await db_client.update_document_status(
            document_id, "failed", organization_id=organization_id, error_message=str(e)
        )
        raise

    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
                logger.debug(f"Cleaned up temp file: {temp_file_path}")
            except Exception as e:
                logger.warning(f"Failed to clean up temp file {temp_file_path}: {e}")
