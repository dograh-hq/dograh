"""The telephony pipeline entry point is where a run becomes 'running'.

The media socket can open while the callee is still ringing, so the run is
claimed only once the stream has started and the pipeline is being set up.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.services.pipecat import run_pipeline as run_pipeline_module


class _ReachedSetup(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [True, False])
async def test_stream_start_claims_run_before_pipeline_setup(monkeypatch, claimed):
    """A stream may still proceed after losing a claim on a nonterminal run."""
    workflow = SimpleNamespace(
        organization_id=7, workflow_configurations=None, user_id=99
    )
    workflow_run = SimpleNamespace(
        workflow_id=1,
        initial_context={},
        definition=SimpleNamespace(workflow_configurations={}),
    )
    finalizer = AsyncMock()
    monkeypatch.setattr(run_pipeline_module, "mark_workflow_run_failed", finalizer)
    mark_running = AsyncMock(return_value=claimed)
    monkeypatch.setattr(
        run_pipeline_module.db_client, "get_workflow", AsyncMock(return_value=workflow)
    )
    monkeypatch.setattr(
        run_pipeline_module.db_client,
        "get_workflow_run",
        AsyncMock(return_value=workflow_run),
    )
    monkeypatch.setattr(
        run_pipeline_module.db_client, "mark_workflow_run_running", mark_running
    )
    monkeypatch.setattr(
        "api.services.configuration.run_model_configuration."
        "get_effective_ai_model_configuration_for_run",
        AsyncMock(side_effect=_ReachedSetup),
    )
    monkeypatch.setattr(
        run_pipeline_module.call_concurrency, "unregister_active_call", AsyncMock()
    )

    with pytest.raises(_ReachedSetup):
        await run_pipeline_module.run_pipeline_telephony(
            websocket=object(),
            provider_name="telnyx",
            workflow_id=1,
            workflow_run_id=44,
            organization_id=7,
            call_id="call-1",
            transport_kwargs={},
        )

    mark_running.assert_awaited_once_with(44, 7)
    if claimed:
        finalizer.assert_awaited_once_with(
            44,
            "Voice pipeline stopped before completion",
            organization_id=7,
            only_if_unfinished=True,
        )
    else:
        finalizer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [False, True, None])
async def test_stream_start_after_terminal_notification_skips_the_pipeline(
    monkeypatch,
    recovered,
):
    """The completed callback closed the run and fired its integrations; a
    stream that starts afterwards must not finalize the same run again."""
    workflow = SimpleNamespace(
        organization_id=7, workflow_configurations=None, user_id=99
    )
    workflow_run = SimpleNamespace(
        workflow_id=1,
        initial_context={},
        state="completed",
        is_completed=recovered is None,
        gathered_context={
            "call_disposition": {
                True: "error",
                False: "agent_not_started",
                None: "completed",
            }[recovered]
        },
        extra={"workflow_completion": {"integrations_only": True}} if recovered else {},
        definition=SimpleNamespace(workflow_configurations={}),
    )
    monkeypatch.setattr(
        run_pipeline_module.db_client, "get_workflow", AsyncMock(return_value=workflow)
    )
    monkeypatch.setattr(
        run_pipeline_module.db_client,
        "get_workflow_run",
        AsyncMock(
            side_effect=[
                SimpleNamespace(workflow_id=1, is_completed=False),
                workflow_run,
            ]
        ),
    )
    monkeypatch.setattr(
        run_pipeline_module.db_client,
        "mark_workflow_run_running",
        AsyncMock(return_value=False),
    )
    setup = AsyncMock(side_effect=_ReachedSetup)
    monkeypatch.setattr(
        "api.services.configuration.run_model_configuration."
        "get_effective_ai_model_configuration_for_run",
        setup,
    )
    monkeypatch.setattr(
        run_pipeline_module.call_concurrency, "unregister_active_call", AsyncMock()
    )

    await run_pipeline_module.run_pipeline_telephony(
        websocket=object(),
        provider_name="telnyx",
        workflow_id=1,
        workflow_run_id=44,
        organization_id=7,
        call_id="call-1",
        transport_kwargs={},
    )

    setup.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_reread_after_lost_claim_still_starts_the_pipeline(monkeypatch):
    """Not knowing why the claim was lost must not drop a live call."""
    workflow = SimpleNamespace(
        organization_id=7, workflow_configurations=None, user_id=99
    )
    workflow_run = SimpleNamespace(
        workflow_id=1,
        initial_context={},
        definition=SimpleNamespace(workflow_configurations={}),
    )
    monkeypatch.setattr(
        run_pipeline_module.db_client, "get_workflow", AsyncMock(return_value=workflow)
    )
    monkeypatch.setattr(
        run_pipeline_module.db_client,
        "get_workflow_run",
        AsyncMock(side_effect=[workflow_run, RuntimeError("db down")]),
    )
    monkeypatch.setattr(
        run_pipeline_module.db_client,
        "mark_workflow_run_running",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "api.services.configuration.run_model_configuration."
        "get_effective_ai_model_configuration_for_run",
        AsyncMock(side_effect=_ReachedSetup),
    )
    monkeypatch.setattr(
        run_pipeline_module.call_concurrency, "unregister_active_call", AsyncMock()
    )

    with pytest.raises(_ReachedSetup):
        await run_pipeline_module.run_pipeline_telephony(
            websocket=object(),
            provider_name="telnyx",
            workflow_id=1,
            workflow_run_id=44,
            organization_id=7,
            call_id="call-1",
            transport_kwargs={},
        )


async def test_missing_browser_workflow_does_not_claim_run(monkeypatch):
    db = run_pipeline_module.db_client
    monkeypatch.setattr(db, "get_workflow", AsyncMock(return_value=None))
    claim = AsyncMock()
    monkeypatch.setattr(db, "mark_workflow_run_running", claim)
    with pytest.raises(HTTPException) as exc:
        await run_pipeline_module._run_pipeline_smallwebrtc_impl(object(), 1, 44, 99)
    assert exc.value.status_code == 404
    claim.assert_not_awaited()
