"""Exercise the database constraints without going through Enterprise capture."""

from uuid import uuid4

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from api.db.models import (
    LeadCallModel,
    LeadContactModel,
    LeadContactPhoneModel,
    LeadListModel,
    LeadPhoneModel,
    LeadRecordModel,
    LeadSubmissionModel,
    OrganizationModel,
    WorkflowModel,
    WorkflowRunModel,
)


@pytest.fixture
async def directory(async_session):
    async def create(model, **values):
        return await async_session.scalar(
            insert(model).values(**values).returning(model.id)
        )

    async def number(org, phone):
        phone_id = await create(
            LeadPhoneModel, organization_id=org, phone=phone, first_source="manual"
        )
        contact_id = await create(LeadContactModel, organization_id=org)
        link_id = await create(
            LeadContactPhoneModel,
            organization_id=org,
            phone_id=phone_id,
            contact_id=contact_id,
            is_primary=True,
        )
        return {"phone_id": phone_id, "link_id": link_id}

    org = await create(OrganizationModel, provider_id=str(uuid4()))
    other = await create(OrganizationModel, provider_id=str(uuid4()))
    first = await number(org, "+12025550143")
    second = await number(org, "+12025550144")
    foreign = await number(other, "+12025550143")
    return create, org, first, second, foreign


@pytest.fixture
async def call_keys(directory):
    create, org, *_ = directory
    workflow = await create(WorkflowModel, organization_id=org, name="Call")
    run = await create(
        WorkflowRunModel, workflow_id=workflow, name="Call", mode="twilio"
    )
    return {"organization_id": org, "workflow_id": workflow, "workflow_run_id": run}


async def test_call_cannot_mix_phones_links_or_run_workspaces(
    async_session, directory, call_keys
):
    create, org, first, second, foreign = directory
    unrelated = await create(WorkflowModel, organization_id=org, name="Unrelated")
    write = insert(LeadCallModel).values(**call_keys)
    for invalid in (
        {**first, "link_id": second["link_id"]},
        {**first, "link_id": foreign["link_id"]},
        foreign,
        {**foreign, "link_id": None},
        {**first, "workflow_id": unrelated},
    ):
        with pytest.raises(IntegrityError) as exc:
            async with async_session.begin_nested():
                await async_session.execute(write.values(**invalid))
        assert exc.value.orig.sqlstate == "23503"

    # A shared line has no attributed contact but still belongs to this run's workspace.
    await async_session.execute(write.values(phone_id=first["phone_id"]))
    call = update(LeadCallModel).where(
        LeadCallModel.workflow_run_id == call_keys["workflow_run_id"]
    )
    await async_session.execute(call.values(link_id=first["link_id"]))
    with pytest.raises(IntegrityError):
        async with async_session.begin_nested():
            await async_session.execute(call.values(**foreign))


@pytest.mark.parametrize("parent", ["run", "workflow", "unscoped_workflow", "phone"])
async def test_parent_changes_cannot_move_an_existing_call_across_workspaces(
    async_session, directory, call_keys, parent
):
    create, org, first, _, _ = directory
    other = await create(OrganizationModel, provider_id=str(uuid4()))
    if parent == "phone":
        # A shared call has no link to independently constrain its phone.
        phone = await create(
            LeadPhoneModel,
            organization_id=org,
            phone="+12025550145",
            first_source="inbound",
        )
        first = {"phone_id": phone, "link_id": None}
    await async_session.execute(insert(LeadCallModel).values(**call_keys, **first))
    if parent == "run":
        target = await create(WorkflowModel, organization_id=other, name="Other")
        change = (
            update(WorkflowRunModel)
            .where(WorkflowRunModel.id == call_keys["workflow_run_id"])
            .values(workflow_id=target)
        )
    elif parent == "phone":
        change = (
            update(LeadPhoneModel)
            .where(LeadPhoneModel.id == first["phone_id"])
            .values(organization_id=other)
        )
    else:
        change = (
            update(WorkflowModel)
            .where(WorkflowModel.id == call_keys["workflow_id"])
            .values(organization_id=other if parent == "workflow" else None)
        )
    with pytest.raises(IntegrityError) as exc:
        async with async_session.begin_nested():
            await async_session.execute(change)
    assert exc.value.orig.sqlstate == "23503"


async def test_same_workspace_run_move_and_deletion_preserve_call_lifecycle(
    async_session, directory, call_keys
):
    create, org, first, *_ = directory
    target = await create(WorkflowModel, organization_id=org, name="Same workspace")
    run_id = call_keys["workflow_run_id"]
    await async_session.execute(insert(LeadCallModel).values(**call_keys, **first))
    await async_session.execute(
        update(WorkflowRunModel)
        .where(WorkflowRunModel.id == run_id)
        .values(workflow_id=target)
    )
    row = select(LeadCallModel).where(LeadCallModel.workflow_run_id == run_id)
    call = await async_session.scalar(row)
    assert (call.organization_id, call.workflow_id, call.phone_id, call.link_id) == (
        org,
        target,
        first["phone_id"],
        first["link_id"],
    )
    await async_session.execute(
        delete(WorkflowRunModel).where(WorkflowRunModel.id == run_id)
    )
    assert await async_session.scalar(row) is None


async def test_list_rows_and_submissions_require_consistent_phone_links(
    async_session, directory
):
    create, org, first, second, foreign = directory
    list_id = await create(
        LeadListModel,
        organization_id=org,
        name="Leads",
        source="upload",
        match_field="phone_number",
    )
    record_id = await create(
        LeadRecordModel,
        organization_id=org,
        list_id=list_id,
        record_key="one",
        fields={},
        **first,
    )
    submission_id = await create(
        LeadSubmissionModel,
        organization_id=org,
        record_id=record_id,
        outcome="created",
        fields={},
        **first,
    )
    for model, row_id in (
        (LeadRecordModel, record_id),
        (LeadSubmissionModel, submission_id),
    ):
        row = update(model).where(model.id == row_id)
        for invalid in (
            {"link_id": second["link_id"]},
            foreign,
            {**foreign, "link_id": None},
        ):
            with pytest.raises(IntegrityError) as exc:
                async with async_session.begin_nested():
                    await async_session.execute(row.values(**invalid))
            assert exc.value.orig.sqlstate == "23503"
        await async_session.execute(row.values(link_id=None))

    # A CRM tombstone clears both references. A leftover link would bypass a
    # nullable composite foreign key.
    row = update(LeadRecordModel).where(LeadRecordModel.id == record_id)
    with pytest.raises(IntegrityError) as exc:
        async with async_session.begin_nested():
            await async_session.execute(
                row.values(phone_id=None, link_id=first["link_id"])
            )
    assert exc.value.orig.sqlstate == "23514"
    await async_session.execute(row.values(phone_id=None, link_id=None))
