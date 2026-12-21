from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import tenant_session
from api.db.models import (
    ExternalCredentialModel,
    OrganizationModel,
    UserModel,
    WorkflowRecordingModel,
)

pytestmark = pytest.mark.asyncio


async def test_recording_and_credential_reads_are_scoped(db_session, async_session):
    user = UserModel(provider_id=str(uuid4()))
    owner = OrganizationModel(provider_id=str(uuid4()))
    other = OrganizationModel(provider_id=str(uuid4()))
    async_session.add_all([user, owner, other])
    await async_session.flush()
    recording = WorkflowRecordingModel(
        recording_id="hello",
        organization_id=owner.id,
        created_by=user.id,
        storage_backend="s3",
        storage_key="example.wav",
        transcript="Example recording",
    )
    credential = ExternalCredentialModel(
        name="test",
        organization_id=owner.id,
        created_by=user.id,
        credential_data={},
    )
    async_session.add_all([recording, credential])
    await async_session.flush()

    rid, short_id, uuid = (
        recording.id,
        recording.recording_id,
        credential.credential_uuid,
    )
    assert await db_session.get_recording_by_id(rid, owner.id) == recording
    assert (
        await db_session.get_recording_by_recording_id(short_id, owner.id) == recording
    )
    assert await db_session.get_active_recording_ids({rid}, owner.id) == {rid}
    assert await db_session.has_active_recordings(owner.id)
    assert await db_session.check_recording_id_exists(short_id, owner.id)
    assert await db_session.get_recordings(owner.id) == [recording]
    assert await db_session.get_credential_by_uuid(uuid, owner.id) == credential
    assert await db_session.get_credentials_for_organization(owner.id) == [credential]

    assert await db_session.get_recording_by_id(rid, other.id) is None
    assert await db_session.get_recording_by_recording_id(short_id, other.id) is None
    assert await db_session.get_active_recording_ids({rid}, other.id) == set()
    assert not await db_session.has_active_recordings(other.id)
    assert not await db_session.check_recording_id_exists(short_id, other.id)
    assert await db_session.get_recordings(other.id) == []
    assert await db_session.get_credential_by_uuid(uuid, other.id) is None
    assert await db_session.get_credentials_for_organization(other.id) == []


async def test_load_guard_reports_wrong_org_without_content(db_connection, monkeypatch):
    log = Mock()
    monkeypatch.setattr(tenant_session, "logger", log)
    factory = async_sessionmaker(
        db_connection, join_transaction_mode="create_savepoint"
    )
    transaction = await db_connection.begin()
    try:
        async with factory() as session:
            user = UserModel(provider_id=str(uuid4()))
            org = OrganizationModel(provider_id=str(uuid4()))
            session.add_all([user, org])
            await session.flush()
            recording = WorkflowRecordingModel(
                recording_id="hello",
                organization_id=org.id,
                created_by=user.id,
                storage_backend="s3",
                storage_key="secret.wav",
                transcript="private",
            )
            session.add(recording)
            await session.flush()
            oid, rid = org.id, recording.id
            await session.commit()
        async with tenant_session.tenant_read(factory, oid + 1) as session:
            assert await session.scalar(
                select(WorkflowRecordingModel).where(WorkflowRecordingModel.id == rid)
            )
        log.bind.assert_called_once_with(
            security_event="tenant_scope_mismatch",
            organization_id=oid + 1,
            object_organization_id=oid,
            resource="WorkflowRecordingModel",
            object_id=rid,
        )
    finally:
        await transaction.rollback()


async def test_run_reads_eagerly_load_tenant_for_audit(db_session, async_session):
    from api.db.models import WorkflowModel, WorkflowRunModel

    org = OrganizationModel(provider_id=str(uuid4()))
    async_session.add(org)
    await async_session.flush()
    workflow = WorkflowModel(name="Scoped", organization_id=org.id)
    async_session.add(workflow)
    await async_session.flush()
    run = WorkflowRunModel(name="Scoped run", workflow_id=workflow.id, mode="twilio")
    async_session.add(run)
    await async_session.flush()
    run_id, org_id = run.id, org.id
    async_session.expunge_all()
    loaded = await db_session.get_workflow_run(run_id, organization_id=org_id)
    # tenant_read observes the joined workflow owner without a lazy DB read.
    assert vars(loaded)["workflow"].organization_id == org_id
    assert await db_session.get_workflow_run(run_id, organization_id=org_id + 1) is None
