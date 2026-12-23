from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.services.call_concurrency import CallConcurrencyLimitError
from api.services.telephony.base import VerifiedAgentStream


def _spec():
    return SimpleNamespace(
        prepare_agent_stream=AsyncMock(
            return_value=VerifiedAgentStream(
                call_id="call-1",
                initial_context={"direction": "inbound"},
                gathered_context={},
                logs={},
                transport_kwargs={"private": "transport-only"},
            )
        )
    )


class _FakeWebSocket:
    def __init__(self, query_params: dict[str, str] | None = None):
        self.query_params = query_params or {}
        self.accept = AsyncMock()
        self.close = AsyncMock()


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", [None, "inbound", "outbound"])
async def test_agent_stream_uses_provider_path_param_not_query_param(direction):
    from api.routes.agent_stream import agent_stream_websocket

    websocket = _FakeWebSocket(
        {
            "provider": "twilio",
            "custom": "value",
        }
    )
    workflow = SimpleNamespace(
        id=11,
        user_id=22,
        organization_id=33,
        template_context_variables={"existing": "context"},
        released_definition=SimpleNamespace(id=55, template_context_variables={}),
        current_definition=None,
    )
    workflow_run = SimpleNamespace(id=44)
    spec = _spec()
    context = spec.prepare_agent_stream.return_value.initial_context
    if direction is None:
        context.pop("direction")
    else:
        context["direction"] = direction

    with (
        patch(
            "api.services.pipecat.run_pipeline.run_pipeline_telephony",
            new_callable=AsyncMock,
        ) as pipeline,
        patch("api.routes.agent_stream.telephony_registry") as registry,
        patch("api.routes.agent_stream.db_client") as db_client,
        patch(
            "api.services.telephony.inbound_call.call_concurrency"
        ) as mock_concurrency,
        patch("api.routes.agent_stream.call_concurrency", mock_concurrency),
        patch(
            "api.services.telephony.inbound_call.authorize_workflow_run_start",
            new=AsyncMock(
                return_value=SimpleNamespace(has_quota=True, error_message=None)
            ),
        ),
    ):
        slot = object()
        mock_concurrency.acquire_org_slot = AsyncMock(return_value=slot)
        mock_concurrency.bind_workflow_run = AsyncMock()
        mock_concurrency.release_slot = AsyncMock()
        mock_concurrency.unregister_active_call = AsyncMock()

        registry.get_optional.return_value = spec
        db_client.get_workflow_by_uuid_unscoped = AsyncMock(return_value=workflow)
        db_client.create_workflow_run = AsyncMock(return_value=workflow_run)
        db_client.update_workflow_run = AsyncMock()

        await agent_stream_websocket(websocket, "cloudonix", "agent-uuid")

    registry.get_optional.assert_called_once_with("cloudonix")
    db_client.create_workflow_run.assert_awaited_once()
    mock_concurrency.acquire_org_slot.assert_awaited_once_with(
        workflow.organization_id,
        source="agent_stream:cloudonix",
        timeout=0,
    )
    mock_concurrency.bind_workflow_run.assert_awaited_once_with(slot, workflow_run.id)
    mock_concurrency.unregister_active_call.assert_awaited_once_with(workflow_run.id)
    create_args = db_client.create_workflow_run.await_args.args
    create_kwargs = db_client.create_workflow_run.await_args.kwargs
    assert create_args[2] == "cloudonix"
    assert create_kwargs["organization_id"] == workflow.organization_id
    assert create_kwargs["initial_context"] == {
        "provider": "cloudonix",
        "direction": direction or "inbound",
    }
    assert create_kwargs["definition_id"] == 55
    spec.prepare_agent_stream.assert_awaited_once_with(
        websocket, 33, {"custom": "value"}
    )
    assert create_kwargs["gathered_context"] == {"call_id": "call-1"}
    assert "transport-only" not in str(create_kwargs)
    pipeline.assert_awaited_once()
    assert pipeline.await_args.kwargs["transport_kwargs"] == {
        "private": "transport-only"
    }
    db_client.update_workflow_run.assert_not_awaited()
    websocket.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_stream_marks_run_failed_when_quota_exceeded():
    from api.routes.agent_stream import agent_stream_websocket

    websocket = _FakeWebSocket()
    workflow = SimpleNamespace(
        id=11,
        user_id=22,
        organization_id=33,
        template_context_variables={},
        released_definition=SimpleNamespace(id=55, template_context_variables={}),
        current_definition=None,
    )
    workflow_run = SimpleNamespace(id=44)
    spec = _spec()
    mark_failed_mock = AsyncMock()

    with (
        patch("api.routes.agent_stream.telephony_registry") as registry,
        patch("api.routes.agent_stream.db_client") as db_client,
        patch(
            "api.services.telephony.inbound_call.call_concurrency"
        ) as mock_concurrency,
        patch("api.routes.agent_stream.call_concurrency", mock_concurrency),
        patch(
            "api.services.telephony.inbound_call.authorize_workflow_run_start",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    has_quota=False, error_message="Quota exceeded"
                )
            ),
        ),
        patch(
            "api.services.telephony.inbound_call.mark_workflow_run_failed",
            new=mark_failed_mock,
        ),
    ):
        registry.get_optional.return_value = spec
        db_client.get_workflow_by_uuid_unscoped = AsyncMock(return_value=workflow)
        db_client.create_workflow_run = AsyncMock(return_value=workflow_run)
        db_client.update_workflow_run = AsyncMock()
        mock_concurrency.acquire_org_slot = AsyncMock(return_value=object())
        mock_concurrency.bind_workflow_run = AsyncMock()
        mock_concurrency.unregister_active_call = AsyncMock()

        await agent_stream_websocket(websocket, "cloudonix", "agent-uuid")

    mark_failed_mock.assert_awaited_once_with(
        workflow_run.id, "Quota exceeded", organization_id=workflow.organization_id
    )
    mock_concurrency.unregister_active_call.assert_awaited_once_with(workflow_run.id)
    websocket.close.assert_awaited_once_with(code=1008, reason="Quota exceeded")
    db_client.update_workflow_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_stream_rejects_when_concurrency_limit_reached():
    from api.routes.agent_stream import agent_stream_websocket

    websocket = _FakeWebSocket()
    workflow = SimpleNamespace(
        id=11,
        user_id=22,
        organization_id=33,
        template_context_variables={},
        released_definition=SimpleNamespace(id=55, template_context_variables={}),
        current_definition=None,
    )
    spec = _spec()

    with (
        patch("api.routes.agent_stream.telephony_registry") as registry,
        patch("api.routes.agent_stream.db_client") as db_client,
        patch(
            "api.services.telephony.inbound_call.call_concurrency"
        ) as mock_concurrency,
        patch("api.routes.agent_stream.call_concurrency", mock_concurrency),
    ):
        registry.get_optional.return_value = spec
        db_client.get_workflow_by_uuid_unscoped = AsyncMock(return_value=workflow)
        db_client.create_workflow_run = AsyncMock()
        mock_concurrency.acquire_org_slot = AsyncMock(
            side_effect=CallConcurrencyLimitError(
                organization_id=workflow.organization_id,
                source="agent_stream:cloudonix",
                wait_time=0,
                max_concurrent=1,
            )
        )

        await agent_stream_websocket(websocket, "cloudonix", "agent-uuid")

    websocket.close.assert_awaited_once_with(
        code=1008,
        reason="Concurrent call limit reached",
    )
    db_client.create_workflow_run.assert_not_awaited()


@pytest.mark.parametrize(
    "outcome", ["unsupported", "rejected", "disconnected", "timeout"]
)
async def test_no_call_side_effects_before_verification(monkeypatch, outcome):
    from api.routes import agent_stream as route

    ws = _FakeWebSocket()
    spec = _spec()
    if outcome == "unsupported":
        spec.prepare_agent_stream = None
    elif outcome == "rejected":
        spec.prepare_agent_stream.return_value = None
    else:
        spec.prepare_agent_stream.side_effect = (
            route.WebSocketDisconnect() if outcome == "disconnected" else TimeoutError()
        )
    monkeypatch.setattr(route.telephony_registry, "get_optional", lambda _: spec)
    db = AsyncMock()
    db.get_workflow_by_uuid_unscoped.return_value = SimpleNamespace(organization_id=7)
    monkeypatch.setattr(route, "db_client", db)
    from api.services.telephony import inbound_call

    for name in (
        "call_concurrency",
        "authorize_workflow_run_start",
        "mark_workflow_run_failed",
    ):
        monkeypatch.setattr(inbound_call, name, AsyncMock())
    await route.agent_stream_websocket(ws, "stub", "workflow")
    inbound_call.call_concurrency.acquire_org_slot.assert_not_awaited()
    db.create_workflow_run.assert_not_awaited()
    inbound_call.authorize_workflow_run_start.assert_not_awaited()
    inbound_call.mark_workflow_run_failed.assert_not_awaited()
