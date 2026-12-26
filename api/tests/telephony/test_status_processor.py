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
    assert "is_completed" not in completion_update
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


def _completed_call_patches():
    return (
        patch("api.services.telephony.status_processor.db_client"),
        patch("api.services.telephony.status_processor.campaign_call_dispatcher"),
        patch(
            "api.services.telephony.status_processor.enqueue_job",
            new_callable=AsyncMock,
        ),
    )


@pytest.mark.asyncio
async def test_completed_call_whose_agent_never_started_is_marked_and_fires_integrations(
    no_disposition_mapping,
):
    """The carrier connected and ended the call, but the media stream never
    started, so the run is still 'initialized' and no pipeline will finalize it."""
    workflow_run = SimpleNamespace(
        id=321,
        campaign_id=None,
        queued_run_id=None,
        state=WorkflowRunState.INITIALIZED.value,
        is_completed=False,
        logs={"telephony_status_callbacks": []},
        gathered_context={"call_id": "call-321"},
        workflow=SimpleNamespace(organization_id=7),
    )
    status = StatusCallbackRequest(
        call_id="call-321", status=TelephonyCallStatus.COMPLETED, duration="11"
    )

    db_patch, dispatcher_patch, enqueue_patch = _completed_call_patches()
    with (
        db_patch as mock_db,
        dispatcher_patch as mock_dispatcher,
        enqueue_patch as mock_enqueue,
    ):
        mock_db.get_workflow_run_by_id = AsyncMock(return_value=workflow_run)
        mock_db.update_workflow_run = AsyncMock()
        mock_db.complete_workflow_run_if_initialized = AsyncMock(return_value=True)
        mock_dispatcher.release_call_slot = AsyncMock(return_value=True)

        await _process_status_update(321, status)

    # Only the callback log goes through the plain update; closing the run is
    # the atomic claim.
    assert len(mock_db.update_workflow_run.await_args_list) == 1
    mock_db.complete_workflow_run_if_initialized.assert_awaited_once_with(
        321,
        7,
        gathered_context={
            "call_disposition": "agent_not_started",
            "mapped_call_disposition": "agent_not_started",
            "call_status": "completed",
            "call_id": "call-321",
        },
        call_tags=["agent_not_started"],
        usage_info={"call_duration_seconds": 11},
    )
    mock_enqueue.assert_awaited_once_with(
        FunctionNames.RUN_INTEGRATIONS_POST_WORKFLOW_RUN, 321
    )
    mock_dispatcher.release_call_slot.assert_awaited_once_with(321)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,is_completed",
    [
        (WorkflowRunState.RUNNING.value, False),
        (WorkflowRunState.COMPLETED.value, True),
    ],
)
async def test_completed_call_whose_agent_ran_is_left_to_pipeline_finalization(
    no_disposition_mapping, state, is_completed
):
    workflow_run = SimpleNamespace(
        id=654,
        campaign_id=None,
        queued_run_id=None,
        state=state,
        is_completed=is_completed,
        logs={"telephony_status_callbacks": []},
        gathered_context={"call_id": "call-654"},
        workflow=SimpleNamespace(organization_id=7),
    )
    status = StatusCallbackRequest(
        call_id="call-654", status=TelephonyCallStatus.COMPLETED, duration="42"
    )

    db_patch, dispatcher_patch, enqueue_patch = _completed_call_patches()
    with (
        db_patch as mock_db,
        dispatcher_patch as mock_dispatcher,
        enqueue_patch as mock_enqueue,
    ):
        mock_db.get_workflow_run_by_id = AsyncMock(return_value=workflow_run)
        mock_db.update_workflow_run = AsyncMock()
        mock_dispatcher.release_call_slot = AsyncMock(return_value=True)

        await _process_status_update(654, status)

    for call in mock_db.update_workflow_run.await_args_list:
        assert "is_completed" not in call.kwargs
        assert "gathered_context" not in call.kwargs
        assert "usage_info" not in call.kwargs
    mock_enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_completed_callback_that_loses_the_run_to_the_pipeline_fires_nothing(
    no_disposition_mapping,
):
    """The stream started between this callback's read and its claim, so the
    pipeline owns the run and its integrations."""
    workflow_run = SimpleNamespace(
        id=987,
        campaign_id=None,
        queued_run_id=None,
        state=WorkflowRunState.INITIALIZED.value,
        is_completed=False,
        logs={"telephony_status_callbacks": []},
        gathered_context={"call_id": "call-987"},
        workflow=SimpleNamespace(organization_id=7),
    )
    status = StatusCallbackRequest(
        call_id="call-987", status=TelephonyCallStatus.COMPLETED, duration="3"
    )

    db_patch, dispatcher_patch, enqueue_patch = _completed_call_patches()
    with (
        db_patch as mock_db,
        dispatcher_patch as mock_dispatcher,
        enqueue_patch as mock_enqueue,
    ):
        mock_db.get_workflow_run_by_id = AsyncMock(return_value=workflow_run)
        mock_db.update_workflow_run = AsyncMock()
        mock_db.complete_workflow_run_if_initialized = AsyncMock(return_value=False)
        mock_dispatcher.release_call_slot = AsyncMock(return_value=True)

        await _process_status_update(987, status)

    mock_enqueue.assert_not_awaited()
    assert len(mock_db.update_workflow_run.await_args_list) == 1


@pytest.mark.asyncio
async def test_callback_losing_to_start_failure_does_not_enqueue_again(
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
        mock_db.update_workflow_run = AsyncMock(return_value=None)
        mock_dispatcher.release_call_slot = AsyncMock(return_value=True)

        await _process_status_update(123, status)

    assert mock_db.update_workflow_run.await_args.kwargs["only_if_unfinished"]
    mock_enqueue.assert_not_awaited()
