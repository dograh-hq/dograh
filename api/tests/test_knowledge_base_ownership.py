"""Knowledge base ownership during processing, editing and retrieval.

All files and rows are synthetic. No external storage or embedding API is used.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.db.models import KnowledgeBaseChunkModel
from api.routes import knowledge_base as routes
from api.schemas.knowledge_base import (
    DocumentUploadRequestSchema,
    ProcessDocumentRequestSchema,
)
from api.services import knowledge_base_content as content
from api.tasks import knowledge_base_processing as worker


@pytest.mark.parametrize(
    "lookup_fails", [False, True], ids=["mismatch", "lookup_error"]
)
async def test_worker_must_establish_org_before_writing(monkeypatch, lookup_fails):
    db = SimpleNamespace(
        get_document_by_id=AsyncMock(
            return_value=SimpleNamespace(id=1, organization_id=42)
        ),
        update_document_status=AsyncMock(),
    )
    if lookup_fails:
        db.get_document_by_id.side_effect = RuntimeError("mock lookup unavailable")
    monkeypatch.setattr(worker, "db_client", db)
    args = ({}, 1, "knowledge_base/7/doc/menu.txt", 7, "test")
    if lookup_fails:
        with pytest.raises(RuntimeError, match="mock lookup unavailable"):
            await worker.process_knowledge_base_document(*args)
    else:
        await worker.process_knowledge_base_document(*args)
    db.update_document_status.assert_not_awaited()


def test_document_only_edits_own_upload():
    doc = SimpleNamespace(
        organization_id=42,
        document_uuid="11111111-1111-4111-8111-111111111111",
        filename="menu.txt",
        custom_metadata={
            "s3_key": "knowledge_base/42/22222222-2222-4222-8222-222222222222/menu.txt"
        },
    )
    with pytest.raises(content.DocumentNotEditableError):
        content._editable_storage_key(doc)


@pytest.mark.parametrize("name", ["a/b.txt", "a\\b.txt", ".", ".."])
async def test_upload_filename_rejected_before_signing(name, monkeypatch):
    fs = SimpleNamespace(aget_presigned_post=AsyncMock())
    monkeypatch.setattr(routes, "storage_fs", fs)
    with pytest.raises(HTTPException) as exc:
        await routes.get_upload_url(
            DocumentUploadRequestSchema(filename=name, mime_type="text/plain"),
            user=SimpleNamespace(id=1, selected_organization_id=42),
        )
    assert exc.value.status_code == 400
    fs.aget_presigned_post.assert_not_awaited()


@pytest.mark.parametrize("mode", ["full_document", "chunked"])
@pytest.mark.parametrize("source", ["foreign", "legacy", "valid"])
async def test_retrieval_after_failed_reindex(db_session, monkeypatch, mode, source):
    user, _ = await db_session.get_or_create_user_by_provider_id("kb_review_user")
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        "kb_review_org", user.id
    )
    document_uuid = "11111111-1111-4111-8111-111111111111"
    upload_uuid = (
        "22222222-2222-4222-8222-222222222222" if source == "legacy" else document_uuid
    )
    owner = org.id + 1 if source == "foreign" else org.id
    key = f"knowledge_base/{owner}/{upload_uuid}/example.txt"
    doc = await db_session.create_document(
        organization_id=org.id,
        document_uuid=document_uuid,
        created_by=user.id,
        filename="example.txt",
        file_size_bytes=6,
        file_hash="fixture",
        mime_type="text/plain",
        custom_metadata={"s3_key": key},
        retrieval_mode=mode,
    )
    vector = [1.0] + [0.0] * 1535
    if mode == "full_document":
        await db_session.update_document_full_text(
            doc.id, "sample", organization_id=org.id
        )
    else:
        await db_session.create_chunks_batch(
            [
                KnowledgeBaseChunkModel(
                    document_id=doc.id,
                    organization_id=org.id,
                    chunk_index=0,
                    chunk_text="sample",
                    contextualized_text="sample",
                    chunk_metadata={},
                    embedding_model="fixture",
                    embedding_dimension=1536,
                    embedding=vector,
                    token_count=1,
                )
            ]
        )

    async def retrieve():
        if mode == "full_document":
            return await db_session.get_full_text_documents(org.id, [doc.document_uuid])
        return await db_session.search_similar_chunks(
            vector, org.id, document_uuids=[doc.document_uuid]
        )

    assert len(await retrieve()) == int(source != "foreign")
    assert (
        await db_session.update_document_status(
            doc.id, "failed", organization_id=org.id + 1
        )
        is None
    )
    store = SimpleNamespace(adownload_file=AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "storage_fs", store)
    monkeypatch.setattr(worker, "db_client", db_session)
    job = worker.process_knowledge_base_document(
        {}, doc.id, key, org.id, "fixture", retrieval_mode=mode
    )
    if source == "valid":
        with pytest.raises(RuntimeError, match="download"):
            await job
        store.adownload_file.assert_awaited_once()
    else:
        await job
        store.adownload_file.assert_not_awaited()

    current = await db_session.get_document_by_uuid(doc.document_uuid, org.id)
    if source == "foreign":
        assert current is None
        assert not await retrieve()
        assert not await db_session.get_chunks_for_document(doc.id, org.id)
        assert (
            await db_session.update_document_status(
                doc.id, "completed", organization_id=org.id
            )
            is None
        )
    else:
        assert current.processing_status == "failed"
        assert len(await retrieve()) == 1


async def test_upload_and_processing_bind_the_same_file(monkeypatch, db_session):
    user, _ = await db_session.get_or_create_user_by_provider_id("test_upload")
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        "test_upload_org", user.id
    )
    user.selected_organization_id = org.id
    fs = SimpleNamespace(
        aget_presigned_post=AsyncMock(
            return_value={"url": "https://upload.test/", "fields": {"policy": "signed"}}
        ),
        aget_file_metadata=AsyncMock(return_value={"size": 4}),
    )
    job = AsyncMock()
    monkeypatch.setattr(routes, "db_client", db_session)
    monkeypatch.setattr(routes, "storage_fs", fs)
    monkeypatch.setattr(routes, "capture_tenant_event", AsyncMock())
    monkeypatch.setattr(routes, "enqueue_document_processing", job)
    upload = await routes.get_upload_url(
        DocumentUploadRequestSchema(filename="example.txt", mime_type="text/plain"),
        user=user,
    )
    request = ProcessDocumentRequestSchema(
        document_uuid=upload.document_uuid,
        s3_key=upload.s3_key,
        retrieval_mode="full_document",
    )
    wrong = request.model_copy(
        update={"document_uuid": "22222222-2222-4222-8222-222222222222"}
    )
    with pytest.raises(HTTPException) as exc:
        await routes.process_document(wrong, user=user)
    assert exc.value.status_code == 400
    fs.aget_file_metadata.assert_not_awaited()
    for metadata, error in (
        (None, 400),
        ({"size": worker.MAX_FILE_SIZE_BYTES + 1}, 413),
    ):
        fs.aget_file_metadata.return_value = metadata
        with pytest.raises(HTTPException) as exc:
            await routes.process_document(request, user=user)
        assert exc.value.status_code == error
    job.assert_not_awaited()
    assert not await db_session.get_documents_for_organization(org.id)
    fs.aget_file_metadata.return_value = {"size": 4}
    document = await routes.process_document(request, user=user)
    assert document.file_size_bytes == 4
    job.assert_awaited_once()
    assert job.await_args.kwargs["s3_key"] == upload.s3_key
    assert job.await_args.kwargs["organization_id"] == org.id

    async def download(key, path):
        assert key == upload.s3_key
        Path(path).write_text("text")
        return True

    fs.adownload_file = AsyncMock(side_effect=download)
    monkeypatch.setattr(worker, "db_client", db_session)
    monkeypatch.setattr(worker, "storage_fs", fs)
    monkeypatch.setattr(
        worker.mps_service_key_client,
        "process_document",
        AsyncMock(return_value={"full_text": "text"}),
    )
    args = job.await_args.kwargs
    await worker.process_knowledge_base_document(
        {}, **{**args, "retrieval_mode": "chunked"}
    )
    await worker.process_knowledge_base_document(
        {}, **{**args, "s3_key": upload.s3_key + ".other"}
    )
    fs.adownload_file.assert_not_awaited()
    await worker.process_knowledge_base_document({}, **args)
    await worker.process_knowledge_base_document({}, **args)
    fs.adownload_file.assert_awaited_once()
    current = await db_session.get_document_by_uuid(upload.document_uuid, org.id)
    assert (current.processing_status, current.full_text) == ("completed", "text")
