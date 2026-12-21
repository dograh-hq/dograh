"""ARI events can only act on the connected configuration's call."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.services.telephony import ari_manager


@pytest.fixture
def call(monkeypatch):
    connection = ari_manager.ARIConnection(
        organization_id=3,
        telephony_configuration_id=42,
        ari_endpoint="http://asterisk.test",
        app_name="dograh",
        app_password="test",
    )
    run = SimpleNamespace(
        id=8,
        workflow_id=2,
        mode="ari",
        initial_context={"telephony_configuration_id": 42},
        gathered_context={},
        is_completed=False,
        call_type="outbound",
    )
    db = SimpleNamespace(
        get_workflow_run=AsyncMock(return_value=run), update_workflow_run=AsyncMock()
    )
    monkeypatch.setattr(ari_manager, "db_client", db)
    release = AsyncMock()
    monkeypatch.setattr(ari_manager.call_concurrency, "unregister_active_call", release)
    for method in (
        "_set_channel_run",
        "_mark_ext_channel",
        "_set_pending_bridge",
        "_pop_pending_bridge",
        "_delete_channel",
        "_create_bridge_and_add_channels",
    ):
        monkeypatch.setattr(connection, method, AsyncMock())
    monkeypatch.setattr(connection, "_get_channel_run", AsyncMock(return_value="8"))

    async def media(workflow_id, workflow_run_id, channel_id):
        return channel_id

    monkeypatch.setattr(
        connection, "_create_external_media", AsyncMock(side_effect=media)
    )
    return SimpleNamespace(conn=connection, run=run, db=db, release=release)


@pytest.mark.parametrize(
    "mismatch", ["organization", "configuration", "provider", "missing_config"]
)
async def test_wrong_connection_has_no_side_effects(call, mismatch):
    if mismatch == "organization":
        call.db.get_workflow_run.return_value = None
    elif mismatch == "configuration":
        call.run.initial_context["telephony_configuration_id"] = 43
    elif mismatch == "provider":
        call.run.mode = "twilio"
    else:
        call.run.initial_context = {}
    call.run.gathered_context = {"call_id": "caller"}
    await call.conn._handle_stasis_start("caller", "Up", "8", "2")
    call.run.gathered_context["ext_channel_id"] = "ext"
    await call.conn._complete_bridge_after_ext_ready(
        "ext", {"workflow_run_id": "8", "caller_channel_id": "caller"}
    )
    await call.conn._handle_stasis_end("caller", "8")
    assert call.db.get_workflow_run.await_count == 3
    call.db.get_workflow_run.assert_awaited_with(8, organization_id=3)
    call.db.update_workflow_run.assert_not_awaited()
    call.conn._create_external_media.assert_not_awaited()
    call.conn._set_channel_run.assert_not_awaited()
    call.conn._create_bridge_and_add_channels.assert_not_awaited()
    call.conn._delete_channel.assert_not_awaited()
    call.release.assert_not_awaited()


async def test_stale_or_unrelated_channels_cannot_start_bridge_or_end_call(call):
    await call.conn._handle_stasis_start("caller", "Up", "8", "3")
    call.conn._get_channel_run.return_value = "99"
    await call.conn._handle_stasis_start("caller", "Up", "8", "2")
    call.run.gathered_context = {"call_id": "caller", "ext_channel_id": "other"}
    await call.conn._complete_bridge_after_ext_ready(
        "ext", {"workflow_run_id": "8", "caller_channel_id": "caller"}
    )
    await call.conn._handle_stasis_end("ext", "8")
    call.db.update_workflow_run.assert_not_awaited()
    call.conn._create_external_media.assert_not_awaited()
    call.conn._set_channel_run.assert_not_awaited()
    call.conn._create_bridge_and_add_channels.assert_not_awaited()
    call.release.assert_not_awaited()


@pytest.mark.parametrize("direction", ["inbound", "outbound"])
async def test_current_channel_can_start_and_bridge(call, direction):
    call.run.call_type = direction
    if direction == "inbound":
        call.run.gathered_context["call_id"] = "caller"
        call.conn._get_channel_run.return_value = None
    await call.conn._handle_stasis_start("caller", "Up", "8", "2")
    call.conn._create_external_media.assert_awaited_once()
    args = call.db.update_workflow_run.await_args.kwargs
    assert args["organization_id"] == 3 and args["run_id"] == 8
    call.run.gathered_context = args["gathered_context"]
    ext = call.run.gathered_context["ext_channel_id"]
    call.conn._create_bridge_and_add_channels.return_value = "bridge"
    await call.conn._complete_bridge_after_ext_ready(
        ext, {"workflow_run_id": "8", "caller_channel_id": "caller"}
    )
    call.conn._create_bridge_and_add_channels.assert_awaited_once_with(["caller", ext])
    call.db.update_workflow_run.assert_awaited_with(
        run_id=8,
        organization_id=3,
        gathered_context={"ext_channel_id": ext, "bridge_id": "bridge"},
    )
