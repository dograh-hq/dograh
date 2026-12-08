from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.enums import TelephonyCallStatus, WorkflowRunState
from api.services.telephony.status_processor import (
    StatusCallbackRequest,
    _process_status_update,
)
from api.tasks.function_names import FunctionNames


@pytest.mark.asyncio
async def test_initialized_no_answer_enqueues_workflow_completion(
    no_disposition_mapping,
):
    workflow_run = SimpleNamespace(
        id=123,
        campaign_id=None,
        queued_run_id=None,
        state=WorkflowRunState.INITIALIZED.value,
        is_completed=False,
        logs={"telephony_status_callbacks": []},
        gathered_context={"call_tags": ["existing"]},
        workflow=SimpleNamespace(organization_id=7),
    )
    status = StatusCallbackRequest(
        call_id="call-123",
        status="No-Answer",
    )

    with (
        patch("api.services.telephony.status_processor.db_client") as mock_db,
        patch(
            "api.services.telephony.status_processor.campaign_call_dispatcher"
        ) as mock_dispatcher,
        patch(
            "api.services.telephony.status_processor.enqueue_job",
            new_callable=AsyncMock,
        ) as mock_enqueue,
    ):
        mock_db.get_workflow_run_by_id = AsyncMock(return_value=workflow_run)
        mock_db.update_workflow_run = AsyncMock()
        mock_dispatcher.release_call_slot = AsyncMock(return_value=True)

        await _process_status_update(123, status)

    log_update = mock_db.update_workflow_run.await_args_list[0].kwargs
    callback_log = log_update["logs"]["telephony_status_callbacks"][0]
    assert callback_log["status"] == "no-answer"
    assert callback_log["call_id"] == "call-123"

    completion_update = mock_db.update_workflow_run.await_args_list[1].kwargs
    assert completion_update["run_id"] == 123
    assert completion_update["is_completed"] is True
    assert completion_update["state"] == WorkflowRunState.COMPLETED.value
    assert completion_update["usage_info"] == {"call_duration_seconds": 0}
    assert completion_update["gathered_context"] == {
        "call_tags": ["existing", "not_connected", "telephony_no-answer"],
        "call_disposition": "no-answer",
        "mapped_call_disposition": "no-answer",
        # No conversation happened, so how the call ended is also the whole
        # outcome. Recorded so `call_status` covers every run, not just the
        # ones that reached the engine.
        "call_status": "no-answer",
        "call_id": "call-123",
        "telephony_reason": "no_answer",
    }
    mock_enqueue.assert_awaited_once_with(
        FunctionNames.RUN_INTEGRATIONS_POST_WORKFLOW_RUN, 123
    )
    mock_dispatcher.release_call_slot.assert_awaited_once_with(123)


@pytest.mark.asyncio
async def test_running_terminal_status_does_not_enqueue_workflow_completion(
    no_disposition_mapping,
):
    workflow_run = SimpleNamespace(
        id=456,
        campaign_id=None,
        queued_run_id=None,
        state=WorkflowRunState.RUNNING.value,
        is_completed=False,
        logs={"telephony_status_callbacks": []},
        gathered_context={"call_tags": ["not_connected"]},
        workflow=SimpleNamespace(organization_id=7),
    )
    status = StatusCallbackRequest(
        call_id="call-456",
        status=TelephonyCallStatus.FAILED,
        duration="7",
    )

    with (
        patch("api.services.telephony.status_processor.db_client") as mock_db,
        patch(
            "api.services.telephony.status_processor.campaign_call_dispatcher"
        ) as mock_dispatcher,
        patch(
            "api.services.telephony.status_processor.enqueue_job",
            new_callable=AsyncMock,
        ) as mock_enqueue,
    ):
        mock_db.get_workflow_run_by_id = AsyncMock(return_value=workflow_run)
        mock_db.update_workflow_run = AsyncMock()
        mock_dispatcher.release_call_slot = AsyncMock(return_value=True)

        await _process_status_update(456, status)

    completion_update = mock_db.update_workflow_run.await_args_list[1].kwargs
    assert "usage_info" not in completion_update
    assert completion_update["gathered_context"]["call_tags"] == [
        "not_connected",
        "telephony_failed",
    ]
    mock_enqueue.assert_not_awaited()
    mock_dispatcher.release_call_slot.assert_awaited_once_with(456)


@pytest.mark.asyncio
async def test_failed_call_records_twilio_sip_and_error_codes(
    no_disposition_mapping,
):
    workflow_run = SimpleNamespace(
        id=789,
        campaign_id=None,
        queued_run_id=None,
        state=WorkflowRunState.INITIALIZED.value,
        is_completed=False,
        logs={"telephony_status_callbacks": []},
        gathered_context={"call_tags": []},
        workflow=SimpleNamespace(organization_id=7),
    )
    status = StatusCallbackRequest(
        call_id="call-789",
        status=TelephonyCallStatus.FAILED,
        duration="0",
        extra={"SipResponseCode": "404", "ErrorCode": "13224"},
    )

    with (
        patch("api.services.telephony.status_processor.db_client") as mock_db,
        patch(
            "api.services.telephony.status_processor.campaign_call_dispatcher"
        ) as mock_dispatcher,
        patch(
            "api.services.telephony.status_processor.enqueue_job",
            new_callable=AsyncMock,
        ),
    ):
        mock_db.get_workflow_run_by_id = AsyncMock(return_value=workflow_run)
        mock_db.update_workflow_run = AsyncMock()
        mock_dispatcher.release_call_slot = AsyncMock(return_value=True)

        await _process_status_update(789, status)

    gathered = mock_db.update_workflow_run.await_args_list[1].kwargs["gathered_context"]
    assert gathered["telephony_sip_code"] == "404"
    assert gathered["telephony_error_code"] == "13224"
    assert gathered["call_status"] == "failed"
    assert gathered["telephony_reason"] == "invalid_number"


async def _run_terminal_status(status: StatusCallbackRequest) -> dict:
    workflow_run = SimpleNamespace(
        id=321,
        campaign_id=None,
        queued_run_id=None,
        state=WorkflowRunState.INITIALIZED.value,
        is_completed=False,
        logs={"telephony_status_callbacks": []},
        gathered_context={"call_tags": []},
        workflow=SimpleNamespace(organization_id=7),
    )
    with (
        patch("api.services.telephony.status_processor.db_client") as mock_db,
        patch(
            "api.services.telephony.status_processor.campaign_call_dispatcher"
        ) as mock_dispatcher,
        patch(
            "api.services.telephony.status_processor.enqueue_job",
            new_callable=AsyncMock,
        ),
    ):
        mock_db.get_workflow_run_by_id = AsyncMock(return_value=workflow_run)
        mock_db.update_workflow_run = AsyncMock()
        mock_dispatcher.release_call_slot = AsyncMock(return_value=True)

        await _process_status_update(321, status)

    return mock_db.update_workflow_run.await_args_list[1].kwargs["gathered_context"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cause", "cause_txt", "expected"),
    [
        (1, "Unallocated (unassigned) number", "invalid_number"),
        (20, "Subscriber absent", "not_reachable"),
        (21, "Call Rejected", "declined"),
        (34, "Circuit/channel congestion", "network_congestion"),
        (38, "Network out of order", "network_failure"),
        (31, "Normal, unspecified", "failed"),
    ],
)
async def test_failed_ari_call_records_hangup_cause_and_reason(
    no_disposition_mapping, cause, cause_txt, expected
):
    gathered = await _run_terminal_status(
        StatusCallbackRequest(
            call_id="chan-1",
            status=TelephonyCallStatus.FAILED,
            duration="0",
            extra={"ari_cause": cause, "ari_cause_txt": cause_txt},
        )
    )

    # Status and disposition stay generic so retries and mappings are unchanged.
    assert gathered["call_disposition"] == "failed"
    assert gathered["call_status"] == "failed"
    assert gathered["telephony_hangup_cause"] == str(cause)
    assert gathered["telephony_hangup_cause_txt"] == cause_txt
    assert gathered["telephony_reason"] == expected


@pytest.mark.asyncio
async def test_provider_supplied_reason_wins(no_disposition_mapping):
    gathered = await _run_terminal_status(
        StatusCallbackRequest(
            call_id="call-2",
            status=TelephonyCallStatus.NO_ANSWER,
            extra={"telephony_reason": "not_reachable", "ari_cause": 19},
        )
    )

    assert gathered["call_disposition"] == "no-answer"
    assert gathered["telephony_reason"] == "not_reachable"


@pytest.mark.asyncio
async def test_busy_without_provider_detail_uses_status(no_disposition_mapping):
    gathered = await _run_terminal_status(
        StatusCallbackRequest(call_id="call-3", status=TelephonyCallStatus.BUSY)
    )

    assert gathered["telephony_reason"] == "busy"
    assert "telephony_hangup_cause" not in gathered


@pytest.mark.asyncio
async def test_pulse_watchdog_busy_line_is_not_reported_as_no_answer(
    no_disposition_mapping,
):
    # Live run 670: Pulse logged "NO ANSWER" but the hangup cause was 17.
    gathered = await _run_terminal_status(
        StatusCallbackRequest(
            call_id="dograh-670-8999f9dc",
            status=TelephonyCallStatus.NO_ANSWER,
            duration="29",
            extra={
                "source": "pulse_unanswered_watchdog",
                "pulse_call_log": {
                    "disposition": "NO ANSWER",
                    "hangupcausecode": "17",
                    "hangupcause": "USER_BUSY",
                },
            },
        )
    )

    assert gathered["call_disposition"] == "no-answer"
    assert gathered["telephony_hangup_cause"] == "17"
    assert gathered["telephony_hangup_cause_txt"] == "USER_BUSY"
    assert gathered["telephony_reason"] == "busy"


@pytest.mark.asyncio
async def test_pulse_call_log_backfill_cause_is_read_from_top_level(
    no_disposition_mapping,
):
    gathered = await _run_terminal_status(
        StatusCallbackRequest(
            call_id="dograh-1-abc",
            status=TelephonyCallStatus.FAILED,
            extra={
                "source": "pulse_call_log",
                "disposition": "FAILED",
                "hangupcausecode": "1",
                "hangupcause": "UNALLOCATED_NUMBER",
            },
        )
    )

    assert gathered["telephony_hangup_cause"] == "1"
    assert gathered["telephony_reason"] == "invalid_number"
