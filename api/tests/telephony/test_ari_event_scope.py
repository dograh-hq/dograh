"""ARI events can only act on the connected configuration's call."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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
        call.conn._redis_client = SimpleNamespace(get=AsyncMock(return_value=None))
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


@pytest.mark.parametrize(
    "direction,mapping,release",
    [("outbound", "8", True), ("outbound", "99", False), ("inbound", "8", False)],
)
async def test_stasis_end_before_caller_persistence(
    call, direction, mapping, release, monkeypatch
):
    call.run.call_type = direction
    call.conn._get_channel_run.return_value = mapping
    delete = AsyncMock()
    monkeypatch.setattr(call.conn, "_delete_channel_run", delete)
    await call.conn._handle_stasis_end("caller", "8")
    if release:
        call.release.assert_awaited_once_with(8)
        delete.assert_awaited_once_with("caller")
    else:
        call.release.assert_not_awaited()
        delete.assert_not_awaited()
    call.conn._delete_channel.assert_not_awaited()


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


@pytest.mark.parametrize(
    "configuration,destination,accepted",
    [(43, "dest", False), (42, "other", False), (42, "dest", True)],
)
async def test_transfer_events_require_connection_and_both_legs(
    call, configuration, destination, accepted, monkeypatch
):
    context = SimpleNamespace(
        workflow_run_id=8,
        call_sid=destination,
        original_call_sid="caller",
        conference_name="c",
    )
    call.run.initial_context["telephony_configuration_id"] = configuration
    call.run.gathered_context = {"call_id": "caller"}
    manager = AsyncMock()
    manager.get_transfer_context.return_value = context
    monkeypatch.setattr(
        call.conn, "_get_transfer_manager", AsyncMock(return_value=manager)
    )
    await call.conn._handle_destination_answered("t", "dest")
    await call.conn._handle_transfer_failed("t", "dest", "busy")
    assert manager.publish_transfer_event.await_count == (2 if accepted else 0)


async def test_legacy_pending_bridge_is_only_consumed_by_owner(call, monkeypatch):
    import json

    redis = AsyncMock()
    pending = {"workflow_run_id": "8", "caller_channel_id": "caller"}
    redis.getdel.return_value = None
    redis.get.return_value = json.dumps(pending)
    redis.eval.return_value = 1
    monkeypatch.setattr(call.conn, "_get_redis", AsyncMock(return_value=redis))
    call.run.gathered_context = {"call_id": "caller", "ext_channel_id": "ext"}
    call.run.initial_context["telephony_configuration_id"] = 43
    pop = ari_manager.ARIConnection._pop_pending_bridge
    assert await pop(call.conn, "ext") is None
    redis.eval.assert_not_awaited()
    call.run.initial_context["telephony_configuration_id"] = 42
    assert await pop(call.conn, "ext") == pending
    redis.eval.assert_awaited_once()


@pytest.mark.parametrize("stage", ["media", "bridge"])
async def test_failed_setup_closes_verified_call_and_releases_capacity(
    call, monkeypatch, stage
):
    failure = AsyncMock(return_value=stage == "media")
    monkeypatch.setattr(ari_manager, "mark_workflow_run_failed", failure)
    call.run.gathered_context = {"call_id": "caller"}
    if stage == "media":
        call.conn._create_external_media.side_effect = None
        call.conn._create_external_media.return_value = None
        await call.conn._handle_stasis_start("caller", "Up", "8", "2")
    else:
        call.run.gathered_context["ext_channel_id"] = "media"
        call.conn._create_bridge_and_add_channels.return_value = None
        await call.conn._complete_bridge_after_ext_ready(
            "media", {"caller_channel_id": "caller", "workflow_run_id": "8"}
        )
    failure.assert_awaited_once_with(
        8,
        "Asterisk could not establish the media bridge",
        only_if_unfinished=True,
        organization_id=3,
    )
    call.release.assert_awaited_once_with(8)
    call.conn._delete_channel.assert_awaited_once_with("caller")


@pytest.mark.parametrize("status", [204, 409])
async def test_attach_channels_distinguishes_no_content_from_http_error(
    call, monkeypatch, status
):
    monkeypatch.delattr(call.conn, "_create_bridge_and_add_channels")
    delete = AsyncMock()
    failure = AsyncMock(return_value=False)
    monkeypatch.setattr(call.conn, "_delete_bridge", delete)
    monkeypatch.setattr(ari_manager, "mark_workflow_run_failed", failure)
    call.run.gathered_context = {"call_id": "caller", "ext_channel_id": "media"}
    session = MagicMock()

    def response(code, body):
        ctx = MagicMock()
        ctx.__aenter__.return_value = SimpleNamespace(
            status=code, text=AsyncMock(return_value=body)
        )
        return ctx

    session.request.side_effect = [
        response(200, '{"id":"bridge"}'),
        response(status, ""),
    ]
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(ari_manager, "user_aiohttp_session", factory)
    await call.conn._complete_bridge_after_ext_ready(
        "media", {"caller_channel_id": "caller", "workflow_run_id": "8"}
    )
    if status == 204:
        delete.assert_not_awaited()
        failure.assert_not_awaited()
        assert (
            call.db.update_workflow_run.await_args.kwargs["gathered_context"][
                "bridge_id"
            ]
            == "bridge"
        )
    else:
        delete.assert_awaited_once_with("bridge")
        failure.assert_awaited_once()
        call.release.assert_awaited_once_with(8)
        call.conn._delete_channel.assert_awaited_once_with("caller")
