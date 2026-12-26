"""Provider, tenant and call boundaries for callbacks on existing runs."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from api import constants
from api.db.models import (
    OrganizationModel,
    TelephonyConfigurationModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.routes import telephony
from api.services.telephony import webhooks
from api.services.telephony.providers.cloudonix import routes as cloudonix
from api.services.telephony.providers.plivo import routes as plivo
from api.services.telephony.providers.telnyx import routes as telnyx
from api.services.telephony.providers.twilio import routes as twilio


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(constants, "TELEPHONY_WS_TOKEN_SECRET", "")
    app = FastAPI()
    app.include_router(telephony.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://example.test/telephony/",
    ) as client:
        yield client


@pytest.fixture
async def calls(async_session, db_session):
    org = OrganizationModel(provider_id=f"webhook-{uuid4()}")
    async_session.add(org)
    await async_session.flush()
    workflow = WorkflowModel(name="webhook", organization_id=org.id)
    config = TelephonyConfigurationModel(
        organization_id=org.id,
        provider="cloudonix",
        name="SIP",
        credentials={"domain_id": "acme.cloudonix.net", "bearer_token": "test-key"},
    )
    default = TelephonyConfigurationModel(
        organization_id=org.id,
        provider="twilio",
        name="default",
        is_default_outbound=True,
        credentials={"account_sid": "AC-test", "auth_token": "test"},
    )
    async_session.add_all([workflow, config, default])
    await async_session.flush()

    def make_run(mode, config_id, call_id):
        return WorkflowRunModel(
            name=mode,
            mode=mode,
            workflow_id=workflow.id,
            initial_context={"provider": mode, "telephony_configuration_id": config_id},
            gathered_context={"call_id": call_id},
        )

    # A later call from another provider has the same carrier-local identifier.
    token = str(uuid4())
    sip = make_run("cloudonix", config.id, token)
    other = make_run("twilio", default.id, token)
    browser = make_run("smallwebrtc", None, "browser")
    async_session.add_all([sip, other, browser])
    await async_session.flush()
    return SimpleNamespace(
        sip=sip, other=other, browser=browser, token=token, org=org, workflow=workflow
    )


@pytest.mark.parametrize(
    "path",
    [
        "cloudonix/status-callback",
        "exotel/status-callback",
        "plivo/ring-callback",
        "plivo/hangup-callback",
        "telnyx/events",
        "twilio/status-callback",
        "vobiz/ring-callback",
        "vobiz/hangup-callback",
        "vonage/events",
    ],
)
async def test_foreign_provider_never_selects_credentials(client, calls, path):
    run = calls.other if path.startswith("cloudonix/") else calls.sip
    with patch.object(webhooks, "get_telephony_provider_for_run") as lookup:
        for target in (run, calls.browser):
            response = await client.post(
                f"{path}/{target.id}", json={"uuid": target.gathered_context["call_id"]}
            )
            assert response.status_code in (200, 404)
            lookup.assert_not_awaited()
            assert not target.logs
            assert not target.is_completed


@pytest.mark.parametrize("path", ["twiml", "plivo-xml", "vobiz-xml", "ncco"])
async def test_answer_routes_only_accept_their_own_run(client, calls, path):
    params = dict(
        workflow_id=calls.workflow.id,
        organization_id=calls.org.id,
        workflow_run_id=calls.sip.id,
    )
    with patch.object(webhooks, "get_telephony_provider_for_run") as lookup:
        response = await client.request(
            "GET" if path == "ncco" else "POST", path, params=params
        )
        assert response.status_code == 404
        lookup.assert_not_awaited()


@pytest.mark.parametrize("field", ["workflow_id", "organization_id"])
async def test_answer_url_must_match_stored_ownership(client, calls, field):
    params = dict(
        workflow_id=calls.workflow.id,
        organization_id=calls.org.id,
        workflow_run_id=calls.other.id,
    )
    params[field] += 1
    with patch.object(webhooks, "get_telephony_provider_for_run") as lookup:
        response = await client.post("twiml", params=params)
        assert response.status_code == 404
        lookup.assert_not_awaited()


async def test_stored_context_and_resolved_config_must_agree(calls, async_session):
    for context in (
        {
            "provider": "twilio",
            "telephony_configuration_id": calls.sip.initial_context[
                "telephony_configuration_id"
            ],
        },
        {
            "provider": "cloudonix",
            "telephony_configuration_id": calls.other.initial_context[
                "telephony_configuration_id"
            ],
        },
        {},  # Legacy run whose current default is Twilio.
    ):
        calls.sip.initial_context = context
        await async_session.flush()
        assert (
            await webhooks.resolve_webhook_run("cloudonix", run_id=calls.sip.id) is None
        )

    # A legacy run with the correct provider still resolves.
    calls.other.initial_context = {}
    await async_session.flush()
    assert await webhooks.resolve_webhook_run("twilio", run_id=calls.other.id)


async def test_cloudonix_status_requires_run_credentials_and_call_id(client, calls):
    path = f"cloudonix/status-callback/{calls.sip.id}"
    event = {"token": calls.token, "status": "ringing"}
    headers = {"x-cx-apikey": "test-key"}
    with patch.object(cloudonix, "_process_status_update") as update:
        for key in (None, "wrong-key"):
            response = await client.post(
                path, json=event, headers={"x-cx-apikey": key} if key else {}
            )
            assert response.status_code == 401
        await client.post(
            path, json={**event, "token": "another-call"}, headers=headers
        )
        await client.post(path, json={"status": "ringing"}, headers=headers)
        update.assert_not_awaited()
        response = await client.post(path, json=event, headers=headers)
        assert response.json() == {"status": "success"}
        update.assert_awaited_once()
        assert update.await_args.args[0] == calls.sip.id


async def test_cdr_matches_domain_and_only_searches_cloudonix_runs(client, calls):
    event = {"session": {"token": calls.token}, "disposition": "ANSWER"}
    with patch.object(cloudonix, "_process_status_update") as update:
        await client.post("cloudonix/cdr", json={**event, "domain": "other"})
        update.assert_not_awaited()
        body = {**event, "domain": "ACME"}
        for headers in ({}, {"x-cx-apikey": "wrong"}):
            assert (
                await client.post("cloudonix/cdr", json=body, headers=headers)
            ).status_code == 401
        update.assert_not_awaited()
        response = await client.post(
            "cloudonix/cdr", json=body, headers={"x-cx-apikey": "test-key"}
        )
        assert response.json() == {"status": "success"}
        update.assert_awaited_once()
        assert update.await_args.args[0] == calls.sip.id


@pytest.mark.parametrize(
    "module,path",
    [
        (cloudonix, "cloudonix/transfer-result"),
        (plivo, "plivo/transfer-result"),
        (telnyx, "telnyx/transfer-result"),
        (telephony, "transfer-result"),
        (twilio, "twilio/transfer-status"),
    ],
)
async def test_transfer_cannot_publish_for_another_provider(
    client, calls, module, path
):
    run = calls.other if module is cloudonix else calls.sip
    manager = AsyncMock()
    manager.get_transfer_context.return_value = SimpleNamespace(
        workflow_run_id=run.id, introduction_audio_url="clip"
    )
    with (
        patch.object(module, "get_call_transfer_manager", return_value=manager),
        patch.object(webhooks, "get_telephony_provider_for_run") as lookup,
    ):
        response = await client.post(
            f"{path}/transfer", json={"data": {"event_type": "call.answered"}}
        )
        assert response.status_code in (200, 404)
        lookup.assert_not_awaited()
        manager.publish_transfer_event.assert_not_awaited()


async def test_ambiguous_call_id_cannot_choose_between_runs(calls, async_session):
    duplicate = WorkflowRunModel(
        mode="cloudonix",
        name="duplicate",
        workflow_id=calls.workflow.id,
        initial_context=calls.sip.initial_context,
        gathered_context=calls.sip.gathered_context,
    )
    async_session.add(duplicate)
    await async_session.flush()
    assert await webhooks.resolve_webhook_run("cloudonix", call_id=calls.token) is None
    assert await webhooks.resolve_webhook_run("cloudonix", run_id=duplicate.id)
    assert await webhooks.resolve_webhook_run("cloudonix") is None


async def test_ari_socket_rejects_other_providers(client, calls):
    socket = AsyncMock()
    socket.query_params = {
        "workflow_id": str(calls.workflow.id),
        "workflow_run_id": str(calls.other.id),
        "organization_id": str(calls.org.id),
    }
    with patch.object(telephony, "get_telephony_provider_for_run") as lookup:
        await telephony.websocket_ari_endpoint(socket)
    socket.close.assert_awaited_once_with(code=4400, reason="Provider mismatch")
    lookup.assert_not_awaited()


async def test_cloudonix_transfer_requires_the_destination_session(client, calls):
    manager = AsyncMock()
    manager.get_transfer_context.return_value = SimpleNamespace(
        workflow_run_id=calls.sip.id,
        original_call_sid=calls.token,
        call_sid="destination",
        conference_name="conference",
    )
    with patch.object(cloudonix, "get_call_transfer_manager", return_value=manager):
        path = "cloudonix/transfer-result/transfer"
        client.headers["x-cx-apikey"] = "test-key"
        transfer = manager.get_transfer_context.return_value
        transfer.call_sid = None
        assert (
            await client.post(path, json={"status": "busy", "token": "destination"})
        ).status_code == 503
        transfer.call_sid = "destination"
        await client.post(path, json={"status": "busy", "token": "wrong"})
        manager.publish_transfer_event.assert_not_awaited()
        await client.post(path, json={"status": "busy", "token": "destination"})
        manager.publish_transfer_event.assert_awaited_once()


async def test_twilio_transfer_requires_a_signed_destination(client, calls):
    from twilio.request_validator import RequestValidator

    manager = AsyncMock()
    manager.get_transfer_context.return_value = SimpleNamespace(
        workflow_run_id=calls.other.id,
        original_call_sid=calls.token,
        call_sid="CA-destination",
        conference_name="conference",
    )
    with patch.object(telephony, "get_call_transfer_manager", return_value=manager):
        path = "transfer-result/transfer"
        data = {"CallStatus": "busy", "CallSid": "CA-destination"}
        assert (await client.post(path, data=data)).status_code == 401
        manager.publish_transfer_event.assert_not_awaited()
        signature = RequestValidator("test").compute_signature(
            str(client.base_url) + path, data
        )
        response = await client.post(
            path, data=data, headers={"x-twilio-signature": signature}
        )
        assert response.status_code == 200
        manager.publish_transfer_event.assert_awaited_once()


@pytest.mark.parametrize(
    "provider", ["plivo", "vobiz", "twilio", "vonage", "exotel", "cloudonix", "telnyx"]
)
async def test_signed_callback_waits_for_placement_and_preserves_scope(
    provider, monkeypatch
):
    from fastapi import HTTPException

    run = SimpleNamespace(
        id=42,
        workflow_id=3,
        mode=provider,
        is_completed=False,
        workflow=SimpleNamespace(organization_id=7),
        initial_context={"telephony_configuration_id": 12},
        gathered_context={},
    )
    lookup = AsyncMock(return_value=run)
    monkeypatch.setattr(webhooks.db_client, "get_telephony_webhook_run", lookup)
    hook = webhooks.WebhookRun(run, None)
    with patch.object(webhooks.asyncio, "sleep", AsyncMock()):
        with pytest.raises(HTTPException) as pending:
            await hook.verify_call("real")
        assert pending.value.status_code == 503
        lookup.assert_awaited_with(
            provider, run_id=42, workflow_id=3, organization_id=7
        )
        lookup.return_value = SimpleNamespace(
            **{**vars(run), "gathered_context": {"call_id": "real"}}
        )
        assert await hook.verify_call("real")
        assert not await hook.verify_call("different")
        lookup.return_value.initial_context = {"telephony_configuration_id": 99}
        assert not await hook.verify_call("real")


@pytest.mark.parametrize("provider", ["plivo", "vobiz"])
async def test_only_one_call_can_replace_request_uuid(
    calls, async_session, db_session, provider
):
    run = WorkflowRunModel(
        name=provider,
        workflow_id=calls.workflow.id,
        mode=provider,
        gathered_context={
            "call_id": "req",
            f"{provider}_request_uuid": "req",
            "other": "preserved",
        },
    )
    async_session.add(run)
    await async_session.flush()
    args = dict(
        provider=provider, run_id=run.id, organization_id=calls.org.id, request_id="req"
    )
    assert not await db_session.promote_telephony_call(
        **{**args, "organization_id": calls.org.id + 1}, call_id="wrong"
    )
    assert await db_session.promote_telephony_call(**args, call_id="first")
    assert not await db_session.promote_telephony_call(**args, call_id="second")
    await db_session.update_workflow_run(
        run_id=run.id, gathered_context={"call_id": "req"}
    )
    await async_session.refresh(run)
    assert run.gathered_context["call_id"] == "first"
    assert run.gathered_context["other"] == "preserved"


async def test_ambiguous_calls_block_creation_even_without_a_unique_run(
    calls, async_session, db_session
):
    for _ in range(2):
        async_session.add(
            WorkflowRunModel(
                name="duplicate",
                workflow_id=calls.workflow.id,
                mode="whatsapp",
                gathered_context={"call_id": "shared"},
            )
        )
    await async_session.flush()
    assert await db_session.telephony_call_exists(
        "whatsapp", call_id="shared", organization_id=calls.org.id
    )
    assert await db_session.telephony_call_exists("whatsapp", call_id="shared")
    assert not await db_session.telephony_call_exists("dial", call_id="shared")
    assert not await db_session.telephony_call_exists(
        "whatsapp", call_id="shared", organization_id=calls.org.id + 1
    )


async def test_cloudonix_requires_the_configured_application_key():
    provider = cloudonix.CloudonixProvider(
        {"domain_id": "a", "bearer_token": "domain", "api_key": "application"}
    )
    assert not await provider.verify_inbound_signature(
        "", {}, {"x-cx-apikey": "domain"}
    )
    assert await provider.verify_inbound_signature(
        "", {}, {"x-cx-apikey": "application"}
    )
    for malformed in ([], 2, False, {}):
        provider = cloudonix.CloudonixProvider(
            {"domain_id": "a", "bearer_token": "domain", "api_key": malformed}
        )
        assert not await provider.verify_webhook_key("domain")


@pytest.mark.parametrize("provider", ["dial", "twilio", "test-provider"])
async def test_duplicate_rejected_at_insert(calls, async_session, db_session, provider):
    from api.db.workflow_run_client import DuplicateInboundCall
    from api.enums import CallType

    async_session.add(
        WorkflowRunModel(
            name="in",
            workflow_id=calls.workflow.id,
            mode=provider,
            gathered_context={"call_id": "duplicate"},
        )
    )
    await async_session.flush()
    with pytest.raises(DuplicateInboundCall):
        await db_session.create_workflow_run(
            "duplicate",
            calls.workflow.id,
            provider,
            None,
            call_type=CallType.INBOUND,
            organization_id=calls.org.id,
            gathered_context={"call_id": "duplicate"},
        )


@pytest.mark.parametrize("request_id", [None, "request"])
async def test_pending_legacy_plivo_answer_promotes_once(
    calls, async_session, db_session, request_id
):
    run = WorkflowRunModel(
        name="Legacy Plivo",
        mode="plivo",
        workflow=calls.workflow,
        initial_context={
            "telephony_configuration_id": 12,
            "direction": "outbound",
            "called_number": "+15551230002",
        },
        gathered_context={"call_id": "request", "provider": "plivo"},
    )
    async_session.add(run)
    await async_session.flush()
    hook = webhooks.WebhookRun(run, None)
    data = {"CallUUID": "answered", "To": "15551230002"}
    assert not await plivo._matches_plivo_call(hook, data)
    assert not await plivo._matches_plivo_call(
        hook, {**data, "To": "15551230003"}, answer=True
    )
    assert not await plivo._matches_plivo_call(
        hook, {**data, "RequestUUID": "unrelated"}, answer=True
    )
    if request_id:
        data["RequestUUID"] = request_id
    assert await plivo._matches_plivo_call(hook, data, answer=True)
    assert run.gathered_context["plivo_request_uuid"] == "request"
    assert run.gathered_context["call_id"] == "answered"
    assert await plivo._matches_plivo_call(hook, data, answer=True)
    assert not await plivo._matches_plivo_call(
        hook, {**data, "CallUUID": "other"}, answer=True
    )


@pytest.mark.parametrize(
    "change", ["inbound", "running", "completed", "configuration", "final"]
)
async def test_legacy_plivo_upgrade_rechecks_eligibility_under_lock(
    calls, async_session, db_session, change
):
    run = WorkflowRunModel(
        name="Not pending",
        mode="plivo",
        workflow=calls.workflow,
        initial_context={"telephony_configuration_id": 12, "direction": "outbound"},
        gathered_context={"call_id": "request", "provider": "plivo"},
        call_type="inbound" if change == "inbound" else "outbound",
        state="running" if change == "running" else "initialized",
        is_completed=change == "completed",
    )
    if change == "final":
        run.gathered_context["plivo_request_uuid"] = None
    async_session.add(run)
    await async_session.flush()
    assert not await db_session.promote_telephony_call(
        provider="plivo",
        run_id=run.id,
        organization_id=calls.org.id,
        request_id="request",
        call_id="different",
        legacy_plivo_config_id=99 if change == "configuration" else 12,
    )
    assert run.gathered_context["call_id"] == "request"


async def test_configuration_lookup_only_loads_matching_active_accounts(
    calls, async_session, db_session
):
    def config(account, inactive=False):
        return TelephonyConfigurationModel(
            organization_id=calls.org.id,
            provider="example",
            name=str(uuid4()),
            credentials={"account_id": account},
            inactive=inactive,
        )

    account = str(uuid4())
    match = config(account)
    async_session.add_all([match, config(account, inactive=True), config("different")])
    await async_session.flush()
    rows = await db_session.list_active_telephony_configurations_by_provider(
        "example", account_id=account
    )
    assert [row.id for row in rows] == [match.id]
