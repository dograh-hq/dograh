from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import aiohttp
import pytest
import redis.asyncio as aioredis

import api.db
from api.services.telephony import call_transfer_manager
from api.services.telephony.providers.ari.strategies import ARIBridgeSwapStrategy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy,config_id,transfer_run_id,allowed",
    [
        (False, 42, 123, True),
        (True, 42, 123, True),
        (True, None, 123, True),
        (True, 43, 123, False),
        (True, 42, 124, False),
    ],
)
async def test_bridge_swap_preserves_context_saved_after_its_read(
    monkeypatch, legacy, config_id, transfer_run_id, allowed
):
    snapshot = {
        "call_id": "caller-chan",
        "bridge_id": "bridge-1",
        "ext_channel_id": "ext-chan",
        "name": "old",
    }
    stored_context = {**snapshot, "name": "Ada"}

    async def save_patch(*, run_id, gathered_context, organization_id):
        assert organization_id == 7
        stored_context.update(gathered_context)

    monkeypatch.setattr(
        api.db,
        "db_client",
        SimpleNamespace(
            get_workflow_run=AsyncMock(
                return_value=SimpleNamespace(
                    id=123,
                    gathered_context=snapshot,
                    mode="ari",
                    initial_context={"telephony_configuration_id": config_id},
                    is_completed=False,
                )
            ),
            update_workflow_run=AsyncMock(side_effect=save_patch),
            list_telephony_configurations_by_provider=AsyncMock(
                return_value=[SimpleNamespace(id=42)]
            ),
        ),
    )
    manager = SimpleNamespace(
        find_transfer_context_for_call=AsyncMock(
            return_value=SimpleNamespace(
                workflow_run_id=transfer_run_id,
                transfer_id="transfer-1",
                call_sid="dest-chan",
            )
        ),
        remove_transfer_context=AsyncMock(),
    )
    monkeypatch.setattr(
        call_transfer_manager,
        "get_call_transfer_manager",
        AsyncMock(return_value=manager),
    )
    redis_client = AsyncMock()
    redis_client.get.side_effect = [None, "123"] if legacy else ["123"]
    monkeypatch.setattr(aioredis, "from_url", lambda *_args, **_kwargs: redis_client)
    session = MagicMock()
    session.__aenter__.return_value = session
    for request in (session.post, session.delete):
        request.return_value.__aenter__.return_value = SimpleNamespace(status=204)
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: session)

    result = await ARIBridgeSwapStrategy(7, 42).execute_transfer(
        {
            "channel_id": "caller-chan",
            "ari_endpoint": "http://asterisk.test:8088",
            "app_name": "dograh",
            "app_password": "secret",
        }
    )

    assert result is allowed
    api.db.db_client.get_workflow_run.assert_awaited_once_with(123, organization_id=7)
    if config_id is None:
        api.db.db_client.list_telephony_configurations_by_provider.assert_awaited_once_with(
            7, "ari", active_only=False
        )
    manager.find_transfer_context_for_call.assert_awaited_once_with(
        "caller-chan", ari_configuration_id=42
    )
    reads = [call("ari:channel:42:caller-chan")]
    if legacy:
        reads.append(call("ari:channel:caller-chan"))
    assert redis_client.get.await_args_list == reads
    if not allowed:
        api.db.db_client.update_workflow_run.assert_not_awaited()
        session.post.assert_not_called()
        manager.remove_transfer_context.assert_not_awaited()
        return
    assert stored_context["name"] == "Ada"
    assert stored_context["transfer_state"] == "in-progress"
    assert stored_context["transfer_bridge_id"] == "bridge-1"
    assert stored_context["transfer_caller_channel_id"] == "caller-chan"
    assert stored_context["transfer_destination_channel_id"] == "dest-chan"
    manager.remove_transfer_context.assert_awaited_once_with("transfer-1")


async def test_transport_uses_resolved_default_ari_configuration(monkeypatch):
    from api.services.telephony.providers.ari import transport

    config = dict(
        telephony_configuration_id=42,
        ari_endpoint="http://asterisk.test",
        app_name="dograh",
        app_password="secret",
    )
    monkeypatch.setattr(
        transport, "load_credentials_for_transport", AsyncMock(return_value=config)
    )
    monkeypatch.setattr(
        transport, "build_audio_out_mixer", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(transport, "FastAPIWebsocketTransport", MagicMock())
    serializer = MagicMock()
    monkeypatch.setattr(transport, "AsteriskFrameSerializer", serializer)
    monkeypatch.setattr(transport, "FastAPIWebsocketParams", MagicMock())
    audio = SimpleNamespace(
        transport_in_sample_rate=8000,
        transport_out_sample_rate=8000,
        pipeline_sample_rate=16000,
    )
    await transport.create_transport(None, 123, audio, 7, channel_id="caller")
    transport.load_credentials_for_transport.assert_awaited_once_with(
        7, None, expected_provider="ari"
    )
    for name in ("transfer_strategy", "hangup_strategy"):
        strategy = serializer.call_args.kwargs[name]
        assert (strategy.organization_id, strategy.configuration_id) == (7, 42)
