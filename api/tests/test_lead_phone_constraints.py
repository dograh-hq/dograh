"""Exercise the database constraints without going through Enterprise capture."""

from uuid import uuid4

import pytest
from sqlalchemy import insert, update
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


async def test_call_cannot_mix_phones_links_or_run_workspaces(async_session, directory):
    create, org, first, second, foreign = directory
    workflow = await create(WorkflowModel, organization_id=org, name="Call")
    run = await create(
        WorkflowRunModel, workflow_id=workflow, name="Call", mode="twilio"
    )
    for invalid in (
        {**first, "link_id": second["link_id"]},
        {**first, "link_id": foreign["link_id"]},
        foreign,
        {**foreign, "link_id": None},
    ):
        with pytest.raises(IntegrityError) as exc:
            async with async_session.begin_nested():
                await async_session.execute(
                    insert(LeadCallModel).values(workflow_run_id=run, **invalid)
                )
        assert exc.value.orig.sqlstate == "23503"

    # A shared line has no attributed contact but still belongs to this run's workspace.
    await async_session.execute(
        insert(LeadCallModel).values(workflow_run_id=run, phone_id=first["phone_id"])
    )
    call = update(LeadCallModel).where(LeadCallModel.workflow_run_id == run)
    await async_session.execute(call.values(link_id=first["link_id"]))
    with pytest.raises(IntegrityError):
        async with async_session.begin_nested():
            await async_session.execute(call.values(**foreign))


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
