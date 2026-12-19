import asyncio
import base64
import hashlib
import hmac
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from starlette.requests import Request

from api.db.models import (
    OrganizationModel,
    TelephonyConfigurationModel,
    TelephonyPhoneNumberModel,
    WorkflowModel,
)
from api.errors.telephony_errors import TELEPHONY_ERROR_MESSAGES, TelephonyError
from api.routes.telephony import handle_inbound_run, handle_inbound_telephony
from api.services.telephony.providers.plivo.provider import PlivoProvider
from api.services.telephony.providers.plivo.routes import (
    handle_plivo_hangup_callback,
    handle_plivo_transfer_result,
    handle_plivo_transfer_xml,
    handle_plivo_xml_webhook,
)
from api.services.telephony.transfer_event_protocol import TransferContext


def _provider() -> PlivoProvider:
    return PlivoProvider(
        {
            "auth_id": "MA123",
            "auth_token": "plivo-auth-token",
            "from_numbers": ["+15551230002"],
        }
    )


def _request(
    *,
    path: str,
    query: dict[str, str | int],
    form_data: dict[str, str],
    headers: dict[str, str] | None = None,
) -> Request:
    body = urlencode(form_data).encode("utf-8")
    query_string = urlencode(query).encode("utf-8")
    request_headers = [
        (b"content-type", b"application/x-www-form-urlencoded"),
        *[
            (name.lower().encode("ascii"), value.encode("ascii"))
            for name, value in (headers or {}).items()
        ],
    ]

    async def receive():
        return {
            "type": "http.request",
            "body": body,
            "more_body": False,
        }

    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "server": ("example.test", 443),
            "path": path,
            "query_string": query_string,
            "headers": request_headers,
        },
        receive,
    )


def _signature(
    provider: PlivoProvider,
    *,
    path: str,
    query: dict[str, str | int],
    form_data: dict[str, str],
    nonce: str,
) -> str:
    url = f"https://example.test{path}"
    if query:
        url = f"{url}?{urlencode(query)}"
    payload = f"{provider._construct_post_url(url, form_data)}.{nonce}"
    return base64.b64encode(
        hmac.new(
            provider.auth_token.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).digest()
    ).decode("utf-8")


@pytest.fixture
async def shared_plivo_number(async_session, db_session):
    """A parent and two sibling subaccounts all list the same number."""
    routes = {}
    for account in ("MA-parent", "SA-first", "SA-second"):
        org = OrganizationModel(provider_id=f"plivo-routing-{uuid4()}")
        async_session.add(org)
        await async_session.flush()
        config = TelephonyConfigurationModel(
            organization_id=org.id,
            provider="plivo",
            name=account,
            credentials={"auth_id": account, "auth_token": f"test-token-{account}"},
        )
        workflow = WorkflowModel(organization_id=org.id, name=account)
        async_session.add_all([config, workflow])
        await async_session.flush()
        phone = TelephonyPhoneNumberModel(
            organization_id=org.id,
            telephony_configuration_id=config.id,
            address="+12025550123",
            address_normalized="+12025550123",
            address_type="phone",
            inbound_workflow_id=workflow.id,
        )
        async_session.add(phone)
        routes[account] = (config, phone)
    await async_session.flush()
    return routes


def _inbound_request(
    *signers: str,
    account_id: str | None = None,
    path: str = "/api/v1/telephony/inbound/run",
    tamper: bool = False,
) -> Request:
    form = {
        "CallUUID": "inbound-test",
        "Direction": "inbound",
        "From": "12025550100",
        "To": "12025550123",
        "ParentAuthID": "MA-parent",
    }
    if account_id:
        form["AuthID"] = account_id

    def sign(account):
        return _signature(
            PlivoProvider({"auth_token": f"test-token-{account}"}),
            path=path,
            query={},
            form_data=form,
            nonce="1234",
        )

    headers = {
        "X-Plivo-Signature-V3-Nonce": "1234",
        "X-Plivo-Signature-MA-V3": sign("MA-parent"),
    }
    if signers:
        headers["X-Plivo-Signature-V3"] = ",".join(map(sign, signers))
    if tamper:
        form["From"] = "12025550199"
    return _request(path=path, query={}, form_data=form, headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("signer", "auth_id"),
    [("SA-second", None), ("SA-first", "SA-first"), ("MA-parent", None)],
)
async def test_inbound_run_uses_only_the_v3_signer(
    shared_plivo_number, signer, auth_id
):
    config, phone = shared_plivo_number[signer]
    with (
        patch("api.routes.telephony.call_concurrency", new=AsyncMock()) as slots,
        patch(
            "api.routes.telephony._create_inbound_workflow_run", return_value=123
        ) as create,
        patch("api.routes.telephony.set_current_run_id"),
        patch(
            "api.routes.telephony.authorize_workflow_run_start",
            return_value=SimpleNamespace(has_quota=True),
        ),
        patch(
            "api.routes.telephony.get_backend_endpoints",
            return_value=("https://example.test", "wss://example.test"),
        ),
        patch(
            "api.routes.telephony.ws_auth.build_media_ws_url",
            return_value="wss://example.test/stream",
        ),
    ):
        response = await handle_inbound_run(
            _inbound_request("rotated-out", signer, account_id=auth_id)
        )

    assert b"<Stream " in response.body
    slots.acquire_org_slot.assert_awaited_once_with(
        config.organization_id, source="inbound:plivo", timeout=0
    )
    create.assert_awaited_once()
    args, kwargs = create.await_args
    assert args[0] == phone.inbound_workflow_id
    assert args[2] == config.organization_id
    assert args[4].account_id == auth_id
    assert kwargs["telephony_configuration_id"] == config.id
    assert kwargs["from_phone_number_id"] == phone.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("signers", "options"),
    [
        ((), {}),  # A valid parent signature alone cannot select an account.
        (("unknown",), {}),
        (("SA-first",), {"tamper": True}),
        (("SA-first",), {"account_id": "SA-second"}),
        (("SA-first", "SA-second"), {}),
        (("SA-first", "SA-second"), {"account_id": "SA-first"}),
    ],
)
async def test_inbound_run_rejects_unverified_or_ambiguous_routes_before_workflow(
    shared_plivo_number, db_session, signers, options
):
    with (
        patch.object(db_session, "get_workflow") as workflow,
        patch("api.routes.telephony.call_concurrency", new=AsyncMock()) as slots,
    ):
        response = await handle_inbound_run(_inbound_request(*signers, **options))

    assert (
        TELEPHONY_ERROR_MESSAGES[TelephonyError.SIGNATURE_VALIDATION_FAILED].encode()
        in response.body
    )
    workflow.assert_not_awaited()
    slots.acquire_org_slot.assert_not_awaited()


@pytest.mark.asyncio
async def test_inbound_run_rejects_shared_key_even_if_only_one_workflow_is_set(
    shared_plivo_number, async_session
):
    config, phone = shared_plivo_number["SA-second"]
    config.credentials = {**config.credentials, "auth_token": "test-token-SA-first"}
    phone.inbound_workflow_id = None
    await async_session.flush()
    response = await handle_inbound_run(_inbound_request("SA-first"))
    assert (
        TELEPHONY_ERROR_MESSAGES[TelephonyError.SIGNATURE_VALIDATION_FAILED].encode()
        in response.body
    )


@pytest.mark.asyncio
async def test_inbound_candidates_exclude_inactive_numbers_configs_and_deleted_orgs(
    shared_plivo_number, async_session, db_session
):
    parent, _ = shared_plivo_number["MA-parent"]
    _, first_phone = shared_plivo_number["SA-first"]
    second, _ = shared_plivo_number["SA-second"]
    parent.inactive = True
    first_phone.is_active = False
    org = await async_session.get(OrganizationModel, second.organization_id)
    org.deleted_at = datetime.now(UTC)
    await async_session.flush()

    assert not await db_session.list_inbound_routes_by_called_number(
        "plivo", "12025550123"
    )
    response = await handle_inbound_run(_inbound_request("SA-second"))
    # No active route has the number: report that, not a bad signature.
    assert (
        TELEPHONY_ERROR_MESSAGES[TelephonyError.PHONE_NUMBER_NOT_CONFIGURED].encode()
        in response.body
    )


@pytest.mark.asyncio
async def test_inbound_run_does_not_fall_through_when_signer_has_no_workflow(
    shared_plivo_number, async_session
):
    _, phone = shared_plivo_number["SA-first"]
    phone.inbound_workflow_id = None
    await async_session.flush()

    response = await handle_inbound_run(_inbound_request("SA-first"))
    assert (
        TELEPHONY_ERROR_MESSAGES[TelephonyError.WORKFLOW_NOT_FOUND].encode()
        in response.body
    )


@pytest.mark.asyncio
async def test_legacy_inbound_cannot_use_signature_from_another_org(
    shared_plivo_number,
):
    _, phone = shared_plivo_number["SA-first"]
    path = f"/api/v1/telephony/inbound/{phone.inbound_workflow_id}"
    response = await handle_inbound_telephony(
        phone.inbound_workflow_id, _inbound_request("SA-second", path=path)
    )
    assert (
        TELEPHONY_ERROR_MESSAGES[TelephonyError.SIGNATURE_VALIDATION_FAILED].encode()
        in response.body
    )


@pytest.mark.asyncio
async def test_plivo_xml_route_accepts_valid_signature_with_extra_query_param():
    provider = _provider()
    stored_context = {"name": "Ada"}

    async def save_patch(*, run_id, gathered_context):
        stored_context.update(gathered_context)

    query = {
        "workflow_id": 7,
        "workflow_run_id": 123,
        "campaign_id": 42,
        "organization_id": 11,
    }
    form_data = {
        "CallUUID": "call-123",
        "Direction": "outbound",
        "From": "15551230001",
        "To": "15551230002",
    }
    nonce = "nonce-123"
    request = _request(
        path="/api/v1/telephony/plivo-xml",
        query=query,
        form_data=form_data,
        headers={
            "x-plivo-signature-v3": _signature(
                provider,
                path="/api/v1/telephony/plivo-xml",
                query=query,
                form_data=form_data,
                nonce=nonce,
            ),
            "x-plivo-signature-v3-nonce": nonce,
        },
    )

    with (
        patch("api.services.telephony.providers.plivo.routes.db_client") as db_client,
        patch(
            "api.services.telephony.providers.plivo.routes.get_telephony_provider_for_run",
            new_callable=AsyncMock,
            return_value=provider,
        ),
        patch.object(
            provider,
            "get_webhook_response",
            new_callable=AsyncMock,
            return_value="<Response/>",
        ) as get_webhook_response,
    ):
        db_client.get_workflow_run_by_id = AsyncMock(
            # A detached read made before another writer saved the latest name.
            return_value=SimpleNamespace(
                gathered_context={"name": "old"}, workflow_id=7
            )
        )
        db_client.update_workflow_run = AsyncMock(side_effect=save_patch)

        response = await handle_plivo_xml_webhook(
            workflow_id=7,
            workflow_run_id=123,
            organization_id=11,
            request=request,
        )

    assert response.body == b"<Response/>"
    get_webhook_response.assert_awaited_once_with(7, 11, 123)
    db_client.update_workflow_run.assert_awaited_once()
    assert stored_context == {"name": "Ada", "call_id": "call-123"}


@pytest.mark.asyncio
async def test_plivo_status_callback_rejects_missing_signature():
    provider = _provider()
    request = _request(
        path="/api/v1/telephony/plivo/hangup-callback/123",
        query={},
        form_data={"CallUUID": "call-123", "Event": "hangup"},
    )

    with (
        patch("api.services.telephony.providers.plivo.routes.db_client") as db_client,
        patch(
            "api.services.telephony.providers.plivo.routes.get_telephony_provider_for_run",
            new_callable=AsyncMock,
            return_value=provider,
        ),
        patch(
            "api.services.telephony.providers.plivo.routes._process_status_update",
            new_callable=AsyncMock,
        ) as process_status,
    ):
        db_client.get_workflow_run_by_id = AsyncMock(
            return_value=SimpleNamespace(workflow_id=7)
        )
        db_client.get_workflow_by_id = AsyncMock(
            return_value=SimpleNamespace(organization_id=11)
        )

        result = await handle_plivo_hangup_callback(
            workflow_run_id=123, request=request
        )

    assert result == {"status": "error", "reason": "invalid_signature"}
    process_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_destination_answer_is_published_once_for_duplicate_callbacks():
    provider = _provider()
    provider.verify_inbound_signature = AsyncMock(return_value=True)
    request = _request(
        path="/api/v1/telephony/plivo/transfer-xml/conference-1/transfer-1",
        query={},
        form_data={"CallUUID": "destination-call-uuid"},
    )
    context = TransferContext(
        transfer_id="transfer-1",
        call_sid="destination-request-uuid",
        target_number="+15551230003",
        tool_uuid="tool-1",
        original_call_sid="original-call-uuid",
        conference_name="conference-1",
        initiated_at=0,
        workflow_run_id=123,
    )
    manager = SimpleNamespace(
        get_transfer_context=AsyncMock(return_value=context),
        claim_transfer_step=AsyncMock(side_effect=[True, False]),
        publish_transfer_event=AsyncMock(),
        store_transfer_context=AsyncMock(),
    )

    with (
        patch(
            "api.services.telephony.providers.plivo.routes.get_call_transfer_manager",
            new=AsyncMock(return_value=manager),
        ),
        patch("api.services.telephony.providers.plivo.routes.db_client") as db_client,
        patch(
            "api.services.telephony.providers.plivo.routes.get_telephony_provider_for_run",
            new=AsyncMock(return_value=provider),
        ),
    ):
        db_client.get_workflow_run_by_id = AsyncMock(
            return_value=SimpleNamespace(workflow_id=7)
        )
        db_client.get_workflow_by_id = AsyncMock(
            return_value=SimpleNamespace(organization_id=11)
        )

        first_response = await handle_plivo_transfer_xml(
            "conference-1", "transfer-1", request
        )
        duplicate_request = _request(
            path="/api/v1/telephony/plivo/transfer-xml/conference-1/transfer-1",
            query={},
            form_data={"CallUUID": "destination-call-uuid"},
        )
        duplicate_response = await handle_plivo_transfer_xml(
            "conference-1", "transfer-1", duplicate_request
        )

    assert b"<Conference" in first_response.body
    assert b"<Conference" in duplicate_response.body
    manager.publish_transfer_event.assert_awaited_once()
    event = manager.publish_transfer_event.await_args.args[0]
    assert event.action == "destination_answered"
    assert event.transfer_call_sid == "destination-call-uuid"
    manager.store_transfer_context.assert_awaited_once_with(context)


@pytest.mark.asyncio
async def test_original_leg_xml_does_not_publish_destination_answered():
    provider = _provider()
    provider.verify_inbound_signature = AsyncMock(return_value=True)
    request = _request(
        path="/api/v1/telephony/plivo/transfer-xml/conference-1/transfer-1",
        query={"leg": "aleg"},
        form_data={"CallUUID": "original-call-uuid"},
    )
    context = TransferContext(
        transfer_id="transfer-1",
        call_sid="destination-call-uuid",
        target_number="+15551230003",
        tool_uuid="tool-1",
        original_call_sid="original-call-uuid",
        conference_name="conference-1",
        initiated_at=0,
        workflow_run_id=123,
    )
    manager = SimpleNamespace(
        get_transfer_context=AsyncMock(return_value=context),
        publish_transfer_event=AsyncMock(),
    )

    with (
        patch(
            "api.services.telephony.providers.plivo.routes.get_call_transfer_manager",
            new=AsyncMock(return_value=manager),
        ),
        patch("api.services.telephony.providers.plivo.routes.db_client") as db_client,
        patch(
            "api.services.telephony.providers.plivo.routes.get_telephony_provider_for_run",
            new=AsyncMock(return_value=provider),
        ),
    ):
        db_client.get_workflow_run_by_id = AsyncMock(
            return_value=SimpleNamespace(workflow_id=7)
        )
        db_client.get_workflow_by_id = AsyncMock(
            return_value=SimpleNamespace(organization_id=11)
        )

        response = await handle_plivo_transfer_xml(
            "conference-1", "transfer-1", request
        )

    assert b"<Conference" in response.body
    manager.publish_transfer_event.assert_not_awaited()


def _transfer_context() -> TransferContext:
    return TransferContext(
        transfer_id="transfer-1",
        call_sid="destination-call-uuid",
        target_number="+15551230003",
        tool_uuid="tool-1",
        original_call_sid="original-call-uuid",
        conference_name="conference-1",
        initiated_at=0,
        workflow_run_id=123,
    )


async def _invoke_transfer_result(
    hangup_cause: str,
    *,
    claim_result: bool = True,
):
    provider = _provider()
    provider.verify_inbound_signature = AsyncMock(return_value=True)
    request = _request(
        path="/api/v1/telephony/plivo/transfer-result/transfer-1",
        query={},
        form_data={
            "Event": "Hangup",
            "CallUUID": "destination-call-uuid",
            "HangupCause": hangup_cause,
        },
    )
    manager = SimpleNamespace(
        get_transfer_context=AsyncMock(return_value=_transfer_context()),
        claim_transfer_step=AsyncMock(return_value=claim_result),
        publish_transfer_event=AsyncMock(),
        remove_transfer_context=AsyncMock(),
    )

    with (
        patch(
            "api.services.telephony.providers.plivo.routes.get_call_transfer_manager",
            new=AsyncMock(return_value=manager),
        ),
        patch("api.services.telephony.providers.plivo.routes.db_client") as db_client,
        patch(
            "api.services.telephony.providers.plivo.routes.get_telephony_provider_for_run",
            new=AsyncMock(return_value=provider),
        ),
    ):
        db_client.get_workflow_run_by_id = AsyncMock(
            return_value=SimpleNamespace(workflow_id=7)
        )
        db_client.get_workflow_by_id = AsyncMock(
            return_value=SimpleNamespace(organization_id=11)
        )
        response = await handle_plivo_transfer_result("transfer-1", request)

    return response, manager


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hangup_cause", "expected_reason"),
    [
        ("USER_BUSY", "busy"),
        ("NO_ANSWER", "no_answer"),
        ("ORIGINATOR_CANCEL", "no_answer"),
        ("CALL_REJECTED", "call_failed"),
    ],
)
async def test_transfer_result_publishes_terminal_failure(
    hangup_cause: str, expected_reason: str
):
    response, manager = await _invoke_transfer_result(hangup_cause)

    assert response == {"status": "success"}
    manager.publish_transfer_event.assert_awaited_once()
    event = manager.publish_transfer_event.await_args.args[0]
    assert event.reason == expected_reason
    assert event.transfer_call_sid == "destination-call-uuid"
    manager.remove_transfer_context.assert_awaited_once_with("transfer-1")


@pytest.mark.asyncio
async def test_transfer_result_normal_clearing_only_cleans_up_context():
    response, manager = await _invoke_transfer_result("NORMAL_CLEARING")

    assert response == {"status": "success"}
    manager.publish_transfer_event.assert_not_awaited()
    manager.claim_transfer_step.assert_not_awaited()
    manager.remove_transfer_context.assert_awaited_once_with("transfer-1")


@pytest.mark.asyncio
async def test_duplicate_transfer_failure_is_not_published_or_cleaned_up_twice():
    response, manager = await _invoke_transfer_result("USER_BUSY", claim_result=False)

    assert response == {"status": "success"}
    manager.publish_transfer_event.assert_not_awaited()
    manager.remove_transfer_context.assert_not_awaited()


@pytest.mark.asyncio
async def test_transfer_result_without_hangup_cause_remains_pending():
    response, manager = await _invoke_transfer_result("")

    assert response == {"status": "pending"}
    manager.claim_transfer_step.assert_not_awaited()
    manager.publish_transfer_event.assert_not_awaited()
    manager.remove_transfer_context.assert_not_awaited()


@pytest.mark.asyncio
async def test_transfer_result_rejects_unknown_transfer_id():
    request = _request(
        path="/api/v1/telephony/plivo/transfer-result/missing-transfer",
        query={},
        form_data={"Event": "Hangup", "HangupCause": "USER_BUSY"},
    )
    manager = SimpleNamespace(
        get_transfer_context=AsyncMock(return_value=None),
        publish_transfer_event=AsyncMock(),
    )

    with patch(
        "api.services.telephony.providers.plivo.routes.get_call_transfer_manager",
        new=AsyncMock(return_value=manager),
    ):
        response = await handle_plivo_transfer_result("missing-transfer", request)

    assert response == {"status": "error", "reason": "invalid_transfer_id"}
    manager.publish_transfer_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_transfer_result_rejects_invalid_signature():
    provider = _provider()
    provider.verify_inbound_signature = AsyncMock(return_value=False)
    request = _request(
        path="/api/v1/telephony/plivo/transfer-result/transfer-1",
        query={},
        form_data={
            "Event": "Hangup",
            "CallUUID": "destination-call-uuid",
            "HangupCause": "USER_BUSY",
        },
    )
    manager = SimpleNamespace(
        get_transfer_context=AsyncMock(return_value=_transfer_context()),
        claim_transfer_step=AsyncMock(),
        publish_transfer_event=AsyncMock(),
        remove_transfer_context=AsyncMock(),
    )

    with (
        patch(
            "api.services.telephony.providers.plivo.routes.get_call_transfer_manager",
            new=AsyncMock(return_value=manager),
        ),
        patch("api.services.telephony.providers.plivo.routes.db_client") as db_client,
        patch(
            "api.services.telephony.providers.plivo.routes.get_telephony_provider_for_run",
            new=AsyncMock(return_value=provider),
        ),
    ):
        db_client.get_workflow_run_by_id = AsyncMock(
            return_value=SimpleNamespace(workflow_id=7)
        )
        db_client.get_workflow_by_id = AsyncMock(
            return_value=SimpleNamespace(organization_id=11)
        )
        response = await handle_plivo_transfer_result("transfer-1", request)

    assert response == {"status": "error", "reason": "invalid_signature"}
    manager.claim_transfer_step.assert_not_awaited()
    manager.publish_transfer_event.assert_not_awaited()
    manager.remove_transfer_context.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event,managed,mode,expected,failure",
    [
        ("Hangup", True, "saas", True, None),
        ("Hangup", True, "saas", True, "error"),
        ("Hangup", True, "saas", True, "timeout"),
        ("Hangup", True, "saas", False, "signature"),
        ("StopStream", True, "saas", True, None),
        ("stopped", True, "saas", True, None),
        ("StartStream", True, "saas", False, None),
        ("Hangup", False, "saas", False, None),
        ("Hangup", True, "oss", False, None),
    ],
)
async def test_managed_plivo_settlement(
    monkeypatch, event, managed, mode, expected, failure
):
    from api.services.telephony.providers.plivo import _config_loader, billing, routes
    from api.services.telephony.registry import MANAGED_BY
    from api.tasks import arq, managed_calls

    provider = PlivoProvider(
        _config_loader({"managed_by": MANAGED_BY if managed else None})
    )
    provider.verify_inbound_signature = AsyncMock(return_value=failure != "signature")
    monkeypatch.setattr(billing, "DEPLOYMENT_MODE", mode)
    monkeypatch.setattr(
        routes, "get_telephony_provider_for_run", AsyncMock(return_value=provider)
    )
    monkeypatch.setattr(routes, "_process_status_update", AsyncMock())
    monkeypatch.setattr(arq, "enqueue_job", AsyncMock())
    monkeypatch.setattr(
        routes.db_client,
        "get_workflow_run_by_id",
        AsyncMock(return_value=SimpleNamespace(workflow_id=7)),
    )
    monkeypatch.setattr(
        routes.db_client,
        "get_workflow_by_id",
        AsyncMock(return_value=SimpleNamespace(organization_id=11)),
    )
    call_id = str(uuid4())
    request = _request(
        path="/hangup", query={}, form_data={"Event": event, "CallUUID": call_id}
    )
    release = asyncio.Event()
    delivered = asyncio.Event()
    if failure == "error":
        monkeypatch.setattr(managed_calls, "ENQUEUE_RETRY_DELAYS", (0,))
        arq.enqueue_job.side_effect = [ConnectionError("redis unavailable"), None]
    elif failure == "timeout":

        async def blocked(*args, **kwargs):
            await release.wait()
            delivered.set()

        arq.enqueue_job.side_effect = blocked
    response = await asyncio.wait_for(
        handle_plivo_hangup_callback(123, request), timeout=1
    )
    if failure == "signature":
        assert response["reason"] == "invalid_signature"
        routes._process_status_update.assert_not_awaited()
    else:
        assert response == {"status": "success"}
        routes._process_status_update.assert_awaited_once()
    if failure == "timeout":
        assert not delivered.is_set()
        # A simultaneous pipeline exit must not start a second enqueue.
        await billing.notify_managed_call(provider, 11, call_id, 123)
        arq.enqueue_job.assert_awaited_once()
        release.set()
        await asyncio.wait_for(delivered.wait(), timeout=1)
    await asyncio.wait_for(managed_calls.drain_managed_call_enqueues(), timeout=1)
    if expected:
        assert arq.enqueue_job.await_count == (2 if failure == "error" else 1)
        arq.enqueue_job.assert_awaited_with(
            "settle_managed_call",
            "plivo",
            11,
            call_id,
            123,
            _job_id=f"managed-call:plivo:11:{call_id}",
        )
    else:
        arq.enqueue_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_transfer_completion_reports_both_legs():
    with patch(
        "api.services.telephony.providers.plivo.routes.notify_managed_call",
        new_callable=AsyncMock,
    ) as notify:
        await _invoke_transfer_result("NORMAL_CLEARING")
    assert [call.args[1:] for call in notify.await_args_list] == [
        (11, "destination-call-uuid", 123),
        (11, "original-call-uuid", 123),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tampered", [False, True])
async def test_expired_transfer_uses_signed_run_id(monkeypatch, tampered):
    from api.services.telephony.providers.plivo import routes

    provider = _provider()
    provider.is_managed = True
    original, destination = str(uuid4()), str(uuid4())
    manager = AsyncMock()
    manager.get_transfer_context.return_value = None
    monkeypatch.setattr(
        routes, "get_call_transfer_manager", AsyncMock(return_value=manager)
    )
    monkeypatch.setattr(
        routes, "get_telephony_provider_for_run", AsyncMock(return_value=provider)
    )
    monkeypatch.setattr(routes, "notify_managed_call", AsyncMock())
    run = SimpleNamespace(workflow_id=7, gathered_context={"call_id": original})
    monkeypatch.setattr(
        routes.db_client, "get_workflow_run_by_id", AsyncMock(return_value=run)
    )
    monkeypatch.setattr(
        routes.db_client,
        "get_workflow_by_id",
        AsyncMock(return_value=SimpleNamespace(organization_id=11)),
    )
    path = "/api/v1/telephony/plivo/transfer-result/transfer-1"
    form = {
        "Event": "Hangup",
        "CallUUID": destination,
        "HangupCause": "NORMAL_CLEARING",
    }
    signature = _signature(
        provider,
        path=path,
        query={"workflow_run_id": 123},
        form_data=form,
        nonce="1234",
    )
    run_id = 456 if tampered else 123
    request = _request(
        path=path,
        query={"workflow_run_id": run_id},
        form_data=form,
        headers={
            "X-Plivo-Signature-V3": signature,
            "X-Plivo-Signature-V3-Nonce": "1234",
        },
    )
    response = await handle_plivo_transfer_result("transfer-1", request, run_id)
    if tampered:
        assert response["reason"] == "invalid_signature"
        routes.notify_managed_call.assert_not_awaited()
    else:
        assert response == {"status": "success"}
        assert [c.args for c in routes.notify_managed_call.await_args_list] == [
            (provider, 11, destination, 123),
            (provider, 11, original, 123),
        ]
    manager.publish_transfer_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_exhausted_submission_allows_a_later_callback(monkeypatch):
    from api.tasks import arq, managed_calls

    call_id = str(uuid4())
    enqueue = AsyncMock(side_effect=[ConnectionError(), ConnectionError(), None])
    monkeypatch.setattr(arq, "enqueue_job", enqueue)
    monkeypatch.setattr(managed_calls, "ENQUEUE_RETRY_DELAYS", (0,))
    with patch.object(managed_calls.logger, "error") as error:
        await managed_calls.enqueue_managed_call("plivo", 11, call_id, 123)
        await asyncio.wait_for(managed_calls.drain_managed_call_enqueues(), timeout=1)
        error.assert_called_once()
        assert error.call_args.args[1:] == (f"managed-call:plivo:11:{call_id}", 123)
    await managed_calls.enqueue_managed_call("plivo", 11, call_id, 123)
    await asyncio.wait_for(managed_calls.drain_managed_call_enqueues(), timeout=1)
    assert enqueue.await_count == 3
