"""Pulse bills each started minute; the quantity is reported once per call."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.services.telephony.providers.pulse import cost_tracing
from api.services.telephony.providers.pulse.cost_tracing import (
    billed_minutes,
    trace_pulse_minutes,
)

TRACE_ID = "0123456789abcdef0123456789abcdef"
TRACE_URL = f"https://langfuse.example/project/p1/traces/{TRACE_ID}"


@pytest.mark.parametrize(
    "duration, expected",
    [(0, 0), ("0", 0), (None, 0), ("", 0), ("abc", 0), (-5, 0)]
    + [(1, 1), (59, 1), (60, 1), (61, 2), ("125", 3), (59.2, 1)],
)
def test_billed_minutes_rounds_up_started_minutes(duration, expected):
    assert billed_minutes(duration) == expected


def _run(gathered_context):
    return SimpleNamespace(gathered_context=gathered_context)


@pytest.fixture
def db():
    with patch.object(cost_tracing, "db_client") as client:
        client.get_workflow_run_with_context = AsyncMock()
        client.update_workflow_run = AsyncMock()
        yield client


@pytest.fixture
def emit():
    with (
        patch.object(cost_tracing, "emit_usage_observation", return_value=True) as e,
        patch.object(cost_tracing, "set_current_org_id") as org,
    ):
        e.org = org
        yield e


@pytest.mark.asyncio
async def test_reports_minutes_to_the_calls_trace(db, emit):
    db.get_workflow_run_with_context.return_value = (
        _run({"trace_url": TRACE_URL}),
        7,
    )
    await trace_pulse_minutes(1, "61")
    emit.org.assert_called_once_with(7)
    emit.assert_called_once_with(TRACE_ID, "pulse-call", "pulse", {"pulse_minutes": 2})
    db.update_workflow_run.assert_awaited_once_with(
        run_id=1, gathered_context={"pulse_billed_minutes": 2}
    )


@pytest.mark.asyncio
async def test_reports_only_once(db, emit):
    db.get_workflow_run_with_context.return_value = (
        _run({"trace_url": TRACE_URL, "pulse_billed_minutes": 2}),
        7,
    )
    await trace_pulse_minutes(1, "61")
    emit.assert_not_called()


@pytest.mark.asyncio
async def test_zero_duration_reports_nothing(db, emit):
    await trace_pulse_minutes(1, "0")
    emit.assert_not_called()
    db.get_workflow_run_with_context.assert_not_called()


@pytest.mark.asyncio
async def test_missing_trace_is_skipped_and_not_marked(db, emit):
    db.get_workflow_run_with_context.return_value = (_run({}), 7)
    await trace_pulse_minutes(1, "30")
    emit.assert_not_called()
    db.update_workflow_run.assert_not_called()


@pytest.mark.asyncio
async def test_failed_emit_is_not_marked_as_reported(db, emit):
    emit.return_value = False
    db.get_workflow_run_with_context.return_value = (
        _run({"trace_url": TRACE_URL}),
        7,
    )
    await trace_pulse_minutes(1, "30")
    db.update_workflow_run.assert_not_called()
