from datetime import UTC, datetime

import pytest

from api.db.models import OrganizationModel, WorkflowModel, WorkflowRunModel
from api.services.reports.daily_report import DailyReportService


@pytest.mark.asyncio
async def test_daily_report_excludes_unmeasured_call_durations(
    db_session, async_session
):
    organization = OrganizationModel(provider_id="daily-report-duration-test")
    async_session.add(organization)
    await async_session.flush()
    workflow = WorkflowModel(organization_id=organization.id, name="Daily report")
    async_session.add(workflow)
    await async_session.flush()

    cases = {
        "running": {},
        "unmeasured": {"call_duration_seconds": None},
        "zero": {"call_duration_seconds": 0},
        "legacy": {"call_duration_seconds": "15.5"},
    }
    runs = {
        name: WorkflowRunModel(
            name=name,
            mode="twilio",
            workflow_id=workflow.id,
            created_at=datetime(2026, 1, 1, 12, tzinfo=UTC),
            usage_info=usage,
        )
        for name, usage in cases.items()
    }
    async_session.add_all(runs.values())
    await async_session.flush()

    service = DailyReportService()
    report = await service.get_daily_report(organization.id, "2026-01-01", "UTC")
    assert report["metrics"]["total_runs"] == 4
    buckets = {
        bucket["bucket"]: (bucket["count"], bucket["percentage"])
        for bucket in report["call_duration_distribution"]
    }
    assert buckets["0-10"] == (1, 50.0)
    assert buckets["10-30"] == (1, 50.0)

    details = await service.get_daily_runs_detail(organization.id, "2026-01-01", "UTC")
    assert {run["run_id"]: run["duration_seconds"] for run in details} == {
        runs["running"].id: 0.0,
        runs["unmeasured"].id: 0.0,
        runs["zero"].id: 0.0,
        runs["legacy"].id: 15.5,
    }
