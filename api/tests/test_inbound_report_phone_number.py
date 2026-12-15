"""Report exports must show the caller's number for inbound runs.

Inbound runs store the customer as ``caller_number`` and have no
``phone_number``. On outbound runs ``caller_number`` is our own number.
"""

import csv
from datetime import UTC, datetime

import pytest

from api.db.models import OrganizationModel, WorkflowModel, WorkflowRunModel
from api.services.reports.daily_report import DailyReportService
from api.services.reports.run_report import (
    generate_usage_runs_report_csv,
    generate_workflow_report_csv,
)


@pytest.mark.asyncio
async def test_report_exports_show_the_customer_number(db_session, async_session):
    organization = OrganizationModel(provider_id="inbound-report-number-test")
    async_session.add(organization)
    await async_session.flush()
    workflow = WorkflowModel(organization_id=organization.id, name="Inbound report")
    async_session.add(workflow)
    await async_session.flush()

    cases = {
        "inbound": (
            "inbound",
            {"caller_number": "+14155550199", "called_number": "+14155550000"},
        ),
        "inbound_with_callback_number": (
            "inbound",
            {"caller_number": "+14155550188", "called_number": "+14155550000"},
        ),
        "outbound": (
            "outbound",
            {"phone_number": "+14155550123", "caller_number": "+14155550000"},
        ),
        # No customer number recorded: our own number must not stand in for it.
        "outbound_without_phone_number": (
            "outbound",
            {"caller_number": "+14155550000"},
        ),
    }
    runs = {
        name: WorkflowRunModel(
            name=name,
            mode="twilio",
            workflow_id=workflow.id,
            call_type=call_type,
            initial_context=initial_context,
            is_completed=True,
            usage_info={"call_duration_seconds": 42},
            created_at=datetime(2026, 1, 1, 12, tzinfo=UTC),
        )
        for name, (call_type, initial_context) in cases.items()
    }
    # A different callback number collected during the call must not replace
    # the actual caller in any of the three exports.
    runs["inbound_with_callback_number"].gathered_context = {
        "customer_phone_number": "+14155550999"
    }
    async_session.add_all(runs.values())
    await async_session.flush()
    expected = {
        runs["inbound"].id: "+14155550199",
        runs["inbound_with_callback_number"].id: "+14155550188",
        runs["outbound"].id: "+14155550123",
        runs["outbound_without_phone_number"].id: "",
    }

    for generate, scope_id in (
        (generate_workflow_report_csv, workflow.id),
        (generate_usage_runs_report_csv, organization.id),
    ):
        output, _ = await generate(scope_id)
        rows = {
            int(row["Run ID"]): row["Phone Number"] for row in csv.DictReader(output)
        }
        assert rows == expected, generate.__name__

    details = await DailyReportService().get_daily_runs_detail(
        organization.id, "2026-01-01", "UTC"
    )
    assert {run["run_id"]: run["phone_number"] for run in details} == expected
