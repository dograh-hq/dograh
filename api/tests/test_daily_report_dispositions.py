from datetime import UTC, datetime

import pytest

from api.db.models import OrganizationModel, UserModel, WorkflowModel, WorkflowRunModel
from api.enums import WorkflowRunMode
from api.services.reports import DailyReportService


@pytest.mark.asyncio
@pytest.mark.usefixtures("db_session")
@pytest.mark.parametrize(
    ("stored_disposition", "expected_disposition"),
    [
        ('Don\'t call: "busy"', 'Don\'t call: "busy"'),
        (None, "UNKNOWN"),
        ("XFER", "XFER"),
    ],
)
async def test_daily_report_reads_disposition_as_json_text(
    async_session, stored_disposition, expected_disposition
):
    organization = OrganizationModel(provider_id="daily-report-dispositions")
    user = UserModel(provider_id="daily-report-dispositions")
    async_session.add_all([organization, user])
    await async_session.flush()
    workflow = WorkflowModel(
        name="Daily report", user_id=user.id, organization_id=organization.id
    )
    async_session.add(workflow)
    await async_session.flush()
    async_session.add(
        WorkflowRunModel(
            name="Daily report run",
            workflow_id=workflow.id,
            mode=WorkflowRunMode.TWILIO.value,
            gathered_context={"mapped_call_disposition": stored_disposition},
            created_at=datetime(2026, 11, 30, 12, tzinfo=UTC),
        )
    )
    await async_session.flush()

    service = DailyReportService()
    report = await service.get_daily_report(organization.id, "2026-11-30", "UTC")
    details = await service.get_daily_runs_detail(organization.id, "2026-11-30", "UTC")

    assert report["disposition_distribution"] == [
        {"disposition": expected_disposition, "count": 1, "percentage": 100.0}
    ]
    assert report["metrics"]["xfer_count"] == int(expected_disposition == "XFER")
    assert [run["disposition"] for run in details] == [expected_disposition]
