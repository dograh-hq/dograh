from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.enums import WorkflowRunMode, WorkflowRunState
from api.errors.telephony_errors import TelephonyError
from api.routes.telephony import _handle_telephony_websocket, handle_inbound_run, router
from api.services.auth.depends import get_user
from api.services.call_concurrency import CallConcurrencyLimitError
from api.services.enterprise import OutboundPolicyError, enterprise


@pytest.fixture(autouse=True)
def outbound_policy(monkeypatch):
    check = AsyncMock(return_value=None)
    monkeypatch.setattr(enterprise(), "outbound_policy", check)
    return check


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        id=7,
        selected_organization_id=11,
    )
    return app


def _workflow(*, workflow_id: int = 33, user_id: int = 99):
    return SimpleNamespace(
        id=workflow_id,
        user_id=user_id,
        organization_id=11,
        template_context_variables={"template_key": "template-value"},
        released_definition=SimpleNamespace(
            id=77,
            template_context_variables={"template_key": "template-value"},
        ),
        current_definition=None,
    )


def _stub_outbound_setup_lookup(mock_db, *, provider: str = "twilio"):
    """Satisfy the pre-flight setup-checklist read on ``/initiate-call``.

    A configuration with an active number passes the caller-ID requirement, so
    the guard is a no-op — these tests are about everything downstream of it.
    """
    row = SimpleNamespace(id=55, name="Test config", provider=provider, credentials={})
    mock_db.get_telephony_configuration_for_org = AsyncMock(return_value=row)
    mock_db.list_outbound_telephony_configuration_candidates = AsyncMock(
        return_value=[row]
    )
    mock_db.list_phone_numbers_for_config = AsyncMock(
        return_value=[
            SimpleNamespace(
                is_active=True, inbound_workflow_id=None, telephony_trunk_id=None
            )
        ]
    )
    # Twilio has no trunks; the guard skips the query, but a stub keeps the
    # helper usable for SIP providers too.
    mock_db.list_trunks_for_config = AsyncMock(return_value=[])


def _provider():
    return SimpleNamespace(
        PROVIDER_NAME="twilio",
        WEBHOOK_ENDPOINT="twilio/voice",
        validate_config=Mock(return_value=True),
        initiate_call=AsyncMock(
            return_value=SimpleNamespace(
                caller_number="+15550001111",
                provider_metadata={"call_id": "call-123"},
            )
        ),
    )


def test_initiate_call_rejects_incomplete_setup_before_run_creation():
    app = _make_test_app()
    client = TestClient(app)
    provider = _provider()

    with (
        patch("api.routes.telephony.db_client") as mock_db,
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider),
        ),
        patch(
            "api.services.organization_preferences.get_organization_preferences",
            new=AsyncMock(return_value=SimpleNamespace(test_phone_number=None)),
        ),
    ):
        mock_db.get_default_telephony_configuration = AsyncMock(
            return_value=SimpleNamespace(id=55)
        )
        mock_db.get_telephony_configuration_for_org = AsyncMock(
            return_value=SimpleNamespace(
                id=55,
                name="Twilio production",
                provider="twilio",
                credentials={},
            )
        )
        mock_db.list_outbound_telephony_configuration_candidates = AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=55,
                    name="Twilio production",
                    provider="twilio",
                    credentials={},
                )
            ]
        )
        mock_db.list_phone_numbers_for_config = AsyncMock(return_value=[])
        mock_db.create_workflow_run = AsyncMock()

        response = client.post(
            "/telephony/initiate-call",
            json={"workflow_id": 33, "phone_number": "+15551234567"},
        )

    assert response.status_code == 400
    assert "Twilio production" in response.json()["detail"]
    mock_db.create_workflow_run.assert_not_awaited()
    provider.initiate_call.assert_not_awaited()


@pytest.mark.parametrize(
    "outcome",
    ["success", "uncertain", "auth_error", "metadata_error", "blocked", "unavailable"],
)
def test_initiate_call_uses_authenticated_user_for_shared_org_workflow(
    outcome, outbound_policy
):
    from fastapi import HTTPException

    if outcome in ("blocked", "unavailable"):
        outbound_policy.side_effect = OutboundPolicyError(
            "Rejected",
            status_code=409 if outcome == "blocked" else 503,
            disposition=outcome,
        )
    uncertain = outcome == "uncertain"
    from api.services.telephony.base import CallInitiationUncertainError

    app = _make_test_app()
    client = TestClient(app)

    workflow = _workflow()
    provider = _provider()
    if uncertain:
        provider.PROVIDER_NAME = "twilio"
        provider.initiate_call.side_effect = CallInitiationUncertainError(
            "unknown outcome"
        )
    quota_mock = AsyncMock(
        return_value=SimpleNamespace(has_quota=True, error_message="")
    )

    with (
        patch(
            "api.routes.telephony.mark_workflow_run_failed", new_callable=AsyncMock
        ) as fail,
        patch("api.routes.telephony.db_client") as mock_db,
        patch("api.routes.telephony.call_concurrency") as mock_concurrency,
        patch(
            "api.routes.telephony.authorize_workflow_run_start",
            new=quota_mock,
        ),
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider),
        ),
        patch(
            "api.routes.telephony.get_backend_endpoints",
            new=AsyncMock(return_value=("https://api.example.com", "wss://ignored")),
        ),
    ):
        mock_db.record_uncertain_outbound_call = AsyncMock()
        slot = object()
        mock_concurrency.acquire_org_slot = AsyncMock(return_value=slot)
        mock_concurrency.bind_workflow_run = AsyncMock()
        mock_concurrency.release_slot = AsyncMock()
        mock_concurrency.release_workflow_run_slot = AsyncMock()

        mock_db.get_user_configurations = AsyncMock(
            return_value=SimpleNamespace(test_phone_number=None)
        )
        mock_db.get_default_telephony_configuration = AsyncMock(
            return_value=SimpleNamespace(id=55)
        )
        _stub_outbound_setup_lookup(mock_db)
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_db.get_draft_version = AsyncMock(return_value=None)
        mock_db.create_workflow_run = AsyncMock(
            return_value=SimpleNamespace(
                id=501,
                name="WR-TEL-OUT-00000001",
                initial_context={"template_key": "template-value"},
            )
        )
        mock_db.update_workflow_run = AsyncMock()
        if outcome == "auth_error":
            quota_mock.side_effect = HTTPException(status_code=503)
        if outcome == "metadata_error":
            mock_db.update_workflow_run.side_effect = [
                RuntimeError("write failed"),
                None,
            ]

        response = client.post(
            "/telephony/initiate-call",
            json={"workflow_id": workflow.id, "phone_number": "+15551234567"},
        )

    if outcome == "auth_error":
        assert response.status_code == 503
        fail.assert_awaited_once_with(501, "Could not authorize call startup")
        mock_concurrency.release_workflow_run_slot.assert_awaited_once_with(501)
        provider.initiate_call.assert_not_awaited()
        return
    if outcome == "metadata_error":
        assert mock_db.update_workflow_run.await_count == 2
        assert mock_db.update_workflow_run.await_args.kwargs["gathered_context"] == {
            "call_id": "call-123"
        }
        mock_concurrency.release_workflow_run_slot.assert_not_awaited()
        fail.assert_not_awaited()
    if outcome in ("blocked", "unavailable"):
        outbound_policy.assert_awaited_once_with(
            workflow.organization_id, "+15551234567"
        )
        assert response.status_code == (409 if outcome == "blocked" else 503)
        assert response.json()["detail"] == "Rejected"
        provider.initiate_call.assert_not_awaited()
        mock_concurrency.release_workflow_run_slot.assert_awaited_once_with(501)
        fail.assert_awaited_once_with(
            501,
            "Rejected",
            organization_id=workflow.organization_id,
            error_disposition=outcome,
        )
        return
    if uncertain:
        assert response.status_code == 502
        update = mock_db.record_uncertain_outbound_call.await_args
        assert update.args == (501,)
        assert (
            update.kwargs["attempt_digest"]
            == mock_db.create_workflow_run.await_args.kwargs["outbound_attempt_digest"]
        )
        assert update.kwargs["organization_id"] == workflow.organization_id
        assert update.kwargs["provider"] == provider.PROVIDER_NAME
        fail.assert_not_awaited()
        mock_concurrency.release_workflow_run_slot.assert_not_awaited()
        return
    assert response.status_code == 200
    quota_mock.assert_awaited_once_with(
        workflow_id=workflow.id,
        organization_id=workflow.organization_id,
        workflow_run_id=501,
        actor_user=ANY,
    )
    mock_db.get_workflow.assert_awaited_once_with(workflow.id, organization_id=11)

    create_call = mock_db.create_workflow_run.await_args
    create_args = create_call.args
    create_kwargs = create_call.kwargs
    assert create_args[1] == workflow.id
    assert create_kwargs["user_id"] == 7
    assert create_kwargs["organization_id"] == workflow.organization_id
    assert create_kwargs["definition_id"] == 77
    assert create_kwargs["initial_context"]["template_key"] == "template-value"
    assert create_kwargs["initial_context"]["telephony_configuration_id"] == 55
    mock_concurrency.acquire_org_slot.assert_awaited_once_with(
        workflow.organization_id,
        source="telephony_outbound",
        timeout=0,
    )
    mock_concurrency.bind_workflow_run.assert_awaited_once_with(slot, 501)

    initiate_kwargs = provider.initiate_call.await_args.kwargs
    assert initiate_kwargs["workflow_id"] == workflow.id
    # The media websocket URL is keyed on the org, not the workflow owner.
    assert initiate_kwargs["organization_id"] == workflow.organization_id
    webhook_url = initiate_kwargs["webhook_url"]
    assert f"organization_id={workflow.organization_id}" in webhook_url
    # The answer URL carries no workflow owner: nothing downstream scopes on it.
    assert "user_id=" not in webhook_url
    mock_db.get_user_configurations.assert_not_called()


def test_initiate_call_uses_draft_template_context_with_provider_overrides():
    app = _make_test_app()
    client = TestClient(app)

    workflow = _workflow()
    draft = SimpleNamespace(
        id=88,
        template_context_variables={
            "phone_number": "template-phone",
            "called_number": "template-called",
            "provider": "template-provider",
            "draft_only": "kept",
        },
    )
    provider = _provider()
    quota_mock = AsyncMock(
        return_value=SimpleNamespace(has_quota=True, error_message="")
    )

    with (
        patch("api.routes.telephony.db_client") as mock_db,
        patch("api.routes.telephony.call_concurrency") as mock_concurrency,
        patch(
            "api.routes.telephony.authorize_workflow_run_start",
            new=quota_mock,
        ),
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider),
        ),
        patch(
            "api.routes.telephony.get_backend_endpoints",
            new=AsyncMock(return_value=("https://api.example.com", "wss://ignored")),
        ),
    ):
        slot = object()
        mock_concurrency.acquire_org_slot = AsyncMock(return_value=slot)
        mock_concurrency.bind_workflow_run = AsyncMock()
        mock_concurrency.release_slot = AsyncMock()
        mock_concurrency.release_workflow_run_slot = AsyncMock()

        mock_db.get_user_configurations = AsyncMock(
            return_value=SimpleNamespace(test_phone_number=None)
        )
        mock_db.get_default_telephony_configuration = AsyncMock(
            return_value=SimpleNamespace(id=55)
        )
        _stub_outbound_setup_lookup(mock_db)
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_db.get_draft_version = AsyncMock(return_value=draft)
        mock_db.create_workflow_run = AsyncMock(
            return_value=SimpleNamespace(
                id=501,
                name="WR-TEL-OUT-00000001",
                initial_context={},
            )
        )
        mock_db.update_workflow_run = AsyncMock()

        response = client.post(
            "/telephony/initiate-call",
            json={"workflow_id": workflow.id, "phone_number": "+15551234567"},
        )

    assert response.status_code == 200
    mock_db.get_draft_version.assert_awaited_once_with(workflow.id)
    create_kwargs = mock_db.create_workflow_run.await_args.kwargs
    assert create_kwargs["definition_id"] == draft.id
    assert create_kwargs["initial_context"]["phone_number"] == "+15551234567"
    assert create_kwargs["initial_context"]["called_number"] == "+15551234567"
    assert create_kwargs["initial_context"]["provider"] == provider.PROVIDER_NAME
    assert create_kwargs["initial_context"]["draft_only"] == "kept"


def test_initiate_call_uses_organization_preference_phone_number():
    app = _make_test_app()
    client = TestClient(app)

    workflow = _workflow()
    provider = _provider()
    quota_mock = AsyncMock(
        return_value=SimpleNamespace(has_quota=True, error_message="")
    )

    with (
        patch("api.routes.telephony.db_client") as mock_db,
        patch("api.routes.telephony.call_concurrency") as mock_concurrency,
        patch(
            "api.routes.telephony.authorize_workflow_run_start",
            new=quota_mock,
        ),
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider),
        ),
        patch(
            "api.routes.telephony.get_backend_endpoints",
            new=AsyncMock(return_value=("https://api.example.com", "wss://ignored")),
        ),
    ):
        mock_concurrency.acquire_org_slot = AsyncMock(return_value=object())
        mock_concurrency.bind_workflow_run = AsyncMock()
        mock_concurrency.release_slot = AsyncMock()
        mock_concurrency.release_workflow_run_slot = AsyncMock()

        mock_db.get_user_configurations = AsyncMock(
            return_value=SimpleNamespace(test_phone_number="+15550000000")
        )
        mock_db.get_configuration = Mock(
            return_value=SimpleNamespace(value={"test_phone_number": "+15557654321"})
        )
        mock_db.get_default_telephony_configuration = AsyncMock(
            return_value=SimpleNamespace(id=55)
        )
        _stub_outbound_setup_lookup(mock_db)
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_db.get_draft_version = AsyncMock(return_value=None)
        mock_db.create_workflow_run = AsyncMock(
            return_value=SimpleNamespace(
                id=501,
                name="WR-TEL-OUT-00000001",
                initial_context={},
            )
        )
        mock_db.update_workflow_run = AsyncMock()

        response = client.post(
            "/telephony/initiate-call",
            json={"workflow_id": workflow.id},
        )

    assert response.status_code == 200
    assert provider.initiate_call.await_args.kwargs["to_number"] == "+15557654321"
    mock_db.get_user_configurations.assert_not_called()


@pytest.mark.parametrize("ari", [True, False])
def test_initiate_call_rejects_existing_run_for_different_workflow_or_pbx(ari):
    app = _make_test_app()
    client = TestClient(app)

    workflow = _workflow()
    provider = _provider()
    if ari:
        provider.PROVIDER_NAME = "ari"
    quota_mock = AsyncMock(
        return_value=SimpleNamespace(has_quota=True, error_message="")
    )

    with (
        patch("api.routes.telephony.db_client") as mock_db,
        patch("api.routes.telephony.call_concurrency") as mock_concurrency,
        patch(
            "api.routes.telephony.authorize_workflow_run_start",
            new=quota_mock,
        ),
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider),
        ),
    ):
        mock_concurrency.acquire_org_slot = AsyncMock(return_value=object())
        mock_concurrency.bind_workflow_run = AsyncMock()
        mock_concurrency.release_slot = AsyncMock()
        mock_concurrency.release_workflow_run_slot = AsyncMock()

        mock_db.get_user_configurations = AsyncMock(
            return_value=SimpleNamespace(test_phone_number=None)
        )
        mock_db.get_default_telephony_configuration = AsyncMock(
            return_value=SimpleNamespace(id=55)
        )
        _stub_outbound_setup_lookup(mock_db)
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_db.reserve_outbound_attempt = AsyncMock(return_value=False)
        mock_db.get_workflow_run = AsyncMock(
            return_value=SimpleNamespace(
                id=501,
                workflow_id=workflow.id if ari else 44,
                mode="ari",
                call_type="outbound",
                is_completed=False,
                gathered_context={},
                name="WR-TEL-OUT-00000044",
                initial_context={"telephony_configuration_id": 99},
            )
        )

        response = client.post(
            "/telephony/initiate-call",
            json={
                "workflow_id": workflow.id,
                "workflow_run_id": 501,
                "phone_number": "+15551234567",
            },
        )

    if ari:
        assert response.status_code == 409
        assert mock_db.reserve_outbound_attempt.await_args.kwargs["config_id"] == 55
    else:
        assert response.status_code == 400
        assert response.json()["detail"] == "workflow_run_workflow_mismatch"
    mock_db.get_workflow_run.assert_awaited_once_with(501, organization_id=11)
    mock_concurrency.release_slot.assert_awaited_once()
    assert not mock_db.create_workflow_run.called
    assert provider.initiate_call.await_count == 0


def test_initiate_call_rejects_when_concurrency_limit_reached():
    app = _make_test_app()
    client = TestClient(app)

    workflow = _workflow()
    provider = _provider()

    with (
        patch("api.routes.telephony.db_client") as mock_db,
        patch("api.routes.telephony.call_concurrency") as mock_concurrency,
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider),
        ),
    ):
        mock_concurrency.acquire_org_slot = AsyncMock(
            side_effect=CallConcurrencyLimitError(
                organization_id=workflow.organization_id,
                source="telephony_outbound",
                wait_time=0,
                max_concurrent=1,
            )
        )
        mock_db.get_default_telephony_configuration = AsyncMock(
            return_value=SimpleNamespace(id=55)
        )
        _stub_outbound_setup_lookup(mock_db)
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_db.create_workflow_run = AsyncMock()

        response = client.post(
            "/telephony/initiate-call",
            json={"workflow_id": workflow.id, "phone_number": "+15551234567"},
        )

    assert response.status_code == 429
    assert response.json()["detail"] == "Concurrent call limit reached"
    mock_db.create_workflow_run.assert_not_called()
    provider.initiate_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_inbound_run_routes_exotel_without_account_id_by_called_number():
    """Exotel Voicebot webhooks omit AccountSid; route by called number."""
    request = SimpleNamespace(headers={}, url="https://api.example.com/inbound/run")
    provider_class = SimpleNamespace(
        PROVIDER_NAME="exotel",
        generate_validation_error_response=Mock(return_value="not-configured"),
    )
    normalized_data = SimpleNamespace(
        provider="exotel",
        direction="inbound",
        to_number="07314852338",
        from_number="09441233609",
        to_country="IN",
        from_country="IN",
        account_id=None,
        call_id="call-1",
        raw_data={},
        sip_call_id=None,
        sip_headers={},
    )
    config = SimpleNamespace(
        id=55,
        organization_id=11,
        name="exotel-config",
        credentials={"account_sid": "sid123"},
    )
    phone_row = SimpleNamespace(id=77, inbound_workflow_id=33, address="07314852338")
    workflow = SimpleNamespace(id=33, user_id=99)
    provider_instance = SimpleNamespace(
        verify_inbound_signature=AsyncMock(return_value=True),
        start_inbound_stream=AsyncMock(return_value='{"url":"wss://x"}'),
    )

    with (
        patch(
            "api.routes.telephony.parse_webhook_request",
            new=AsyncMock(return_value=({}, "raw-body")),
        ),
        patch(
            "api.routes.telephony._detect_provider",
            new=AsyncMock(return_value=provider_class),
        ),
        patch(
            "api.routes.telephony.normalize_webhook_data",
            return_value=normalized_data,
        ),
        patch("api.routes.telephony.db_client") as mock_db,
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider_instance),
        ),
        patch(
            "api.routes.telephony.get_backend_endpoints",
            new=AsyncMock(
                return_value=("https://api.example.test", "wss://api.example.test")
            ),
        ),
        patch(
            "api.services.telephony.inbound_call.authorize_workflow_run_start",
            new=AsyncMock(),
        ),
        patch(
            "api.services.telephony.inbound_call.call_concurrency"
        ) as mock_concurrency,
    ):
        mock_db.create_workflow_run = AsyncMock(return_value=SimpleNamespace(id=999))
        mock_db.find_inbound_route_by_account = AsyncMock()
        mock_db.find_inbound_route_by_called_number = AsyncMock(
            return_value=(config, phone_row)
        )
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_concurrency.acquire_org_slot = AsyncMock(return_value=object())
        mock_concurrency.bind_workflow_run = AsyncMock()
        mock_concurrency.release_workflow_run_slot = AsyncMock()
        mock_concurrency.release_slot = AsyncMock()

        response = await handle_inbound_run(request)

    mock_db.find_inbound_route_by_account.assert_not_awaited()
    mock_db.find_inbound_route_by_called_number.assert_awaited_once_with(
        provider="exotel",
        to_number="07314852338",
        country_hint="IN",
    )
    provider_instance.start_inbound_stream.assert_awaited_once()
    assert response == '{"url":"wss://x"}'


@pytest.mark.asyncio
async def test_inbound_run_rejects_when_concurrency_limit_reached():
    request = SimpleNamespace(headers={}, url="https://api.example.com/inbound/run")
    provider_class = SimpleNamespace(
        PROVIDER_NAME="twilio",
        generate_validation_error_response=Mock(return_value="limit-response"),
    )
    normalized_data = SimpleNamespace(
        provider="twilio",
        direction="inbound",
        to_number="+15551230000",
        from_number="+15557650000",
        to_country="US",
        from_country="US",
        account_id="acct-1",
        call_id="call-1",
        raw_data={},
        sip_call_id=None,
        sip_headers={},
    )
    config = SimpleNamespace(
        id=55,
        organization_id=11,
        name="Twilio",
        credentials={"account_sid": "AC123"},
    )
    phone_row = SimpleNamespace(id=77, address="+15551230000", inbound_workflow_id=33)
    workflow = SimpleNamespace(id=33, user_id=99)
    provider_instance = SimpleNamespace(
        verify_inbound_signature=AsyncMock(return_value=True)
    )

    with (
        patch(
            "api.routes.telephony.parse_webhook_request",
            new=AsyncMock(return_value=({}, "raw-body")),
        ),
        patch(
            "api.routes.telephony._detect_provider",
            new=AsyncMock(return_value=provider_class),
        ),
        patch(
            "api.routes.telephony.normalize_webhook_data",
            return_value=normalized_data,
        ),
        patch("api.routes.telephony.db_client") as mock_db,
        patch(
            "api.routes.telephony.get_telephony_provider_by_id",
            new=AsyncMock(return_value=provider_instance),
        ),
        patch(
            "api.services.telephony.inbound_call.call_concurrency"
        ) as mock_concurrency,
    ):
        mock_db.find_inbound_route_by_account = AsyncMock(
            return_value=(config, phone_row)
        )
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_db.create_workflow_run = AsyncMock()
        mock_concurrency.acquire_org_slot = AsyncMock(
            side_effect=CallConcurrencyLimitError(
                organization_id=config.organization_id,
                source="inbound:twilio",
                wait_time=0,
                max_concurrent=1,
            )
        )

        response = await handle_inbound_run(request)

    assert response == "limit-response"
    provider_class.generate_validation_error_response.assert_called_once_with(
        TelephonyError.CONCURRENT_CALL_LIMIT
    )
    mock_db.create_workflow_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_smallwebrtc_run_reaching_telephony_websocket_closes_without_running():
    websocket = AsyncMock()
    workflow_run = SimpleNamespace(
        id=501,
        workflow_id=33,
        mode=WorkflowRunMode.SMALLWEBRTC.value,
        state=WorkflowRunState.INITIALIZED.value,
        initial_context={},
        gathered_context={},
    )
    workflow = SimpleNamespace(id=33, organization_id=11, user_id=99)
    provider_lookup = AsyncMock()

    with (
        patch("api.routes.telephony.db_client") as mock_db,
        patch(
            "api.services.telephony.inbound_call.call_concurrency"
        ) as mock_concurrency,
        patch(
            "api.routes.telephony.get_telephony_provider_for_run",
            new=provider_lookup,
        ),
    ):
        mock_concurrency.unregister_active_call = AsyncMock()
        mock_db.get_workflow_run = AsyncMock(return_value=workflow_run)
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_db.update_workflow_run = AsyncMock()

        await _handle_telephony_websocket(websocket, 33, 11, 501)

    mock_db.get_workflow_run.assert_awaited_once_with(501, organization_id=11)
    mock_db.get_workflow.assert_awaited_once_with(33, organization_id=11)
    websocket.close.assert_awaited_once_with(
        code=4400,
        reason=(
            "smallwebrtc runs connect through the WebRTC signaling endpoint, "
            "not the telephony websocket"
        ),
    )
    assert mock_db.update_workflow_run.await_count == 0
    assert provider_lookup.await_count == 0
    mock_concurrency.unregister_active_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_telephony_websocket_leaves_run_initialized_until_stream_starts():
    """Telnyx opens the media socket while the callee is still ringing. The run
    must stay 'initialized' until the stream starts, or a busy / no-answer
    hangup looks like a started pipeline and skips its post-call integrations.
    """
    websocket = AsyncMock()
    workflow_run = SimpleNamespace(
        id=502,
        workflow_id=33,
        mode=WorkflowRunMode.TELNYX.value,
        state=WorkflowRunState.INITIALIZED.value,
        initial_context={"provider": "telnyx"},
        gathered_context={},
    )
    workflow = SimpleNamespace(id=33, organization_id=11, user_id=99)
    provider = SimpleNamespace(PROVIDER_NAME="telnyx", handle_websocket=AsyncMock())

    with (
        patch("api.routes.telephony.db_client") as mock_db,
        patch(
            "api.routes.telephony.get_telephony_provider_for_run",
            new=AsyncMock(return_value=provider),
        ),
    ):
        mock_db.get_workflow_run = AsyncMock(return_value=workflow_run)
        mock_db.get_workflow = AsyncMock(return_value=workflow)
        mock_db.update_workflow_run = AsyncMock()

        await _handle_telephony_websocket(websocket, 33, 11, 502)

    provider.handle_websocket.assert_awaited_once_with(websocket, 33, 11, 502)
    mock_db.update_workflow_run.assert_not_awaited()
