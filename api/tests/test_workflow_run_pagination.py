"""Paging through runs that share a sort value must show every run once."""

import pytest

from api.db.models import (
    CampaignModel,
    OrganizationModel,
    UserModel,
    WorkflowModel,
    WorkflowRunModel,
)

PAGE_SIZE = 10


@pytest.mark.asyncio
async def test_run_listings_page_through_tied_durations(db_session, async_session):
    organization = OrganizationModel(provider_id="run-pagination-test")
    async_session.add(organization)
    await async_session.flush()
    user = UserModel(
        provider_id="run-pagination-user", selected_organization_id=organization.id
    )
    async_session.add(user)
    await async_session.flush()
    workflow = WorkflowModel(
        organization_id=organization.id, user_id=user.id, name="Pagination"
    )
    async_session.add(workflow)
    await async_session.flush()
    campaign = CampaignModel(
        name="Pagination",
        organization_id=organization.id,
        workflow_id=workflow.id,
        created_by=user.id,
        source_id="contacts.csv",
    )
    async_session.add(campaign)
    await async_session.flush()
    # Unanswered calls all have a duration of 0, so ties are the normal case.
    runs = [
        WorkflowRunModel(
            name=f"run-{i}",
            mode="twilio",
            workflow_id=workflow.id,
            campaign_id=campaign.id,
            usage_info={"call_duration_seconds": 0 if i % 3 else 10},
        )
        for i in range(90)
    ]
    async_session.add_all(runs)
    await async_session.flush()
    expected = [
        run.id
        for run in sorted(
            runs,
            key=lambda run: (run.usage_info["call_duration_seconds"], run.id),
            reverse=True,
        )
    ]

    listings = {
        "campaign": lambda **page: db_session.get_campaign_runs_paginated(
            campaign.id, organization.id, **page
        ),
        "workflow": lambda **page: db_session.get_workflow_runs_by_workflow_id(
            workflow.id, organization_id=organization.id, **page
        ),
        "superadmin": lambda **page: db_session.get_workflow_runs_for_superadmin(
            **page
        ),
    }
    for name, listing in listings.items():
        seen = []
        for offset in range(0, len(runs), PAGE_SIZE):
            page, total = await listing(
                limit=PAGE_SIZE, offset=offset, sort_by="duration", sort_order="desc"
            )
            assert total == len(runs), name
            seen += [run["id"] if isinstance(run, dict) else run.id for run in page]
        assert seen == expected, name
