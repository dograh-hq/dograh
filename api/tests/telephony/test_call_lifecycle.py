"""A new adapter gets the same lifecycle without provider-specific recovery."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

from api.services.enterprise import enterprise
from api.services.telephony import inbound_call, registry
from api.services.telephony.base import (
    CallInitiationResult,
    CallInitiationUncertainError,
)
from api.services.telephony.outbound_call import OutboundAttempt


@pytest.fixture
def allowed_destination(monkeypatch):
    check = AsyncMock(return_value=None)
    monkeypatch.setattr(enterprise(), "outbound_policy", check)
    return check


async def test_cancelled_policy_check_fails_run_and_releases_bound_slot(
    allowed_destination, no_disposition_mapping
):
    db = AsyncMock()
    provider = AsyncMock()
    checking = asyncio.Event()

    async def wait_for_decision(*args):
        checking.set()
        await asyncio.Future()

    allowed_destination.side_effect = wait_for_decision
    with (
        patch("api.services.workflow_run_failure.db_client", db),
        patch("api.tasks.arq.enqueue_job", new_callable=AsyncMock),
        patch(
            "api.services.call_concurrency.call_concurrency.release_workflow_run_slot"
        ) as release,
    ):
        task = asyncio.create_task(
            OutboundAttempt().place_interactive(
                db,
                provider,
                workflow_run_id=101,
                organization_id=5,
                config_id=22,
                to_number="+12025550143",
            )
        )
        try:
            await asyncio.wait_for(checking.wait(), timeout=2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    provider.initiate_call.assert_not_awaited()
    db.record_uncertain_outbound_call.assert_not_awaited()
    release.assert_awaited_once_with(101)
    db.update_workflow_run.assert_awaited_once()
    update = db.update_workflow_run.await_args.kwargs
    assert update["run_id"] == 101 and update["organization_id"] == 5
    assert (
        update["is_completed"] and update["gathered_context"]["call_status"] == "error"
    )


@pytest.mark.parametrize("supports_id", [True, False])
@pytest.mark.parametrize(
    "error", [TimeoutError, ConnectionResetError, asyncio.CancelledError]
)
async def test_interrupted_placement_keeps_capacity_and_records_deadline(
    supports_id, error, allowed_destination
):
    db = AsyncMock()
    provider = SimpleNamespace(
        PROVIDER_NAME="example",
        SUPPORTS_ATTEMPT_ID=supports_id,
        initiate_call=AsyncMock(side_effect=error()),
    )
    attempt = OutboundAttempt()
    expected = (
        asyncio.CancelledError
        if error is asyncio.CancelledError
        else CallInitiationUncertainError
    )
    with pytest.raises(expected):
        await attempt.place_interactive(
            db,
            provider,
            workflow_run_id=101,
            organization_id=5,
            config_id=22,
            to_number="+12025550143",
        )
    allowed_destination.assert_awaited_once_with(5, "+12025550143")
    kwargs = provider.initiate_call.await_args.kwargs
    if supports_id:
        assert kwargs["attempt_id"] == attempt.token
    else:
        assert "attempt_id" not in kwargs
    saved = db.record_uncertain_outbound_call.await_args.kwargs
    assert saved["attempt_digest"] == attempt.digest
    assert attempt.token not in str(saved)
    assert saved["deadline"] - saved["started_at"] == timedelta(minutes=20)
    assert saved["provider"] == "example"
    assert saved["config_id"] == 22 and saved["organization_id"] == 5
    provider.initiate_call.assert_awaited_once()


async def test_outbound_rejection_is_distinct_from_a_missing_id(allowed_destination):
    attempt = OutboundAttempt()
    db = AsyncMock()
    provider = SimpleNamespace(
        PROVIDER_NAME="example",
        initiate_call=AsyncMock(
            side_effect=[HTTPException(403), CallInitiationResult("", "queued")]
        ),
    )
    settings = dict(
        workflow_run_id=9, organization_id=5, config_id=2, to_number="+12025550143"
    )
    with pytest.raises(HTTPException):
        await attempt.place_interactive(db, provider, **settings)
    db.record_uncertain_outbound_call.assert_not_awaited()
    with pytest.raises(CallInitiationUncertainError):
        await attempt.place_interactive(db, provider, **settings)
    db.record_uncertain_outbound_call.assert_awaited_once()


@pytest.mark.parametrize("when", ["create", "bind", "quota", "handoff"])
async def test_cancelled_admission_releases_only_its_own_slot(monkeypatch, when):
    slots = AsyncMock()
    slots.acquire_org_slot.return_value = "reservation"
    failed = AsyncMock()
    quota = AsyncMock(return_value=SimpleNamespace(has_quota=True))
    monkeypatch.setattr(inbound_call, "call_concurrency", slots)
    monkeypatch.setattr(inbound_call, "mark_workflow_run_failed", failed)
    monkeypatch.setattr(inbound_call, "authorize_workflow_run_start", quota)
    db = AsyncMock()
    db.create_workflow_run.return_value = SimpleNamespace(id=34)
    if when != "handoff":
        {
            "create": db.create_workflow_run,
            "bind": slots.bind_workflow_run,
            "quota": quota,
        }[when].side_effect = asyncio.CancelledError
    call = inbound_call.InboundCall(
        "example", "carrier", {"telephony_configuration_id": 4}
    )
    workflow = SimpleNamespace(id=42, user_id=3, organization_id=5)
    with pytest.raises(asyncio.CancelledError):
        async with inbound_call.admit_inbound_call(db, workflow, 5, call):
            assert when == "handoff"
            raise asyncio.CancelledError
    assert failed.await_count == int(when != "create")
    if when in {"quota", "handoff"}:
        slots.unregister_active_call.assert_awaited_once_with(34)
        slots.release_slot.assert_not_awaited()
    else:
        slots.release_slot.assert_awaited_once_with("reservation")
        slots.unregister_active_call.assert_not_awaited()


def test_provider_packages_delegate_admission_and_scheduling():
    """Provider code can handle the wire protocol without owning run creation."""
    import ast
    from pathlib import Path

    providers = Path(inbound_call.__file__).parent / "providers"
    reserved = {
        "create_workflow_run",
        "acquire_org_slot",
        "authorize_workflow_run_start",
        "cron",
    }
    violations = []
    for source in providers.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in reserved:
                violations.append(
                    f"{source.relative_to(providers)}:{node.lineno} {name}"
                )
    assert not violations


async def test_disconnect_while_reserving_capacity_returns_the_slot(monkeypatch):
    started, finish = asyncio.Event(), asyncio.Event()

    async def reserve(*args, **kwargs):
        started.set()
        await finish.wait()
        return "reservation"

    slots = AsyncMock()
    slots.acquire_org_slot.side_effect = reserve
    monkeypatch.setattr(inbound_call, "call_concurrency", slots)
    db = AsyncMock()

    async def admit():
        async with inbound_call.admit_inbound_call(
            db, SimpleNamespace(), 5, inbound_call.InboundCall("test", "call", {})
        ):
            pytest.fail("disconnected")

    task = asyncio.create_task(admit())
    await started.wait()
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    slots.release_slot.assert_awaited_once_with("reservation")
    db.create_workflow_run.assert_not_awaited()


@pytest.mark.parametrize(
    "case",
    [
        "wrong_attempt",
        "nonterminal",
        "unconfirmed",
        "wrong_id",
        "wrong_destination",
        "missing_destination",
        "no_config",
        "unsafe_id",
        "not_uncertain",
        "racing_callback",
    ],
)
async def test_status_cannot_claim_a_run_without_verified_terminal_evidence(
    monkeypatch, case
):
    from api.services.telephony import webhooks

    attempt = OutboundAttempt()
    run = SimpleNamespace(
        id=7,
        workflow_id=13,
        workflow=SimpleNamespace(organization_id=5),
        mode="example",
        is_completed=False,
        initial_context={}
        if case == "no_config"
        else {"telephony_configuration_id": 3, "called_number": "+15551234567"},
        extra={"outbound_attempt_digest": attempt.digest},
        gathered_context={"call_initiation_uncertain": case != "not_uncertain"},
    )
    provider = registry.get("twilio").provider_cls({})
    provider.get_call_status = AsyncMock(
        return_value={
            "sid": "other" if case == "wrong_id" else "real",
            "to": None
            if case == "missing_destination"
            else ("+15551234568" if case == "wrong_destination" else "+15551234567"),
            "status": "ringing" if case == "unconfirmed" else "completed",
        }
    )
    run.mode = provider.PROVIDER_NAME
    webhook = webhooks.WebhookRun(run, provider)
    request = SimpleNamespace(
        query_params={
            "attempt_token": "wrong" if case == "wrong_attempt" else attempt.token
        }
    )
    parsed = {
        "call_id": "x/y" if case == "unsafe_id" else "real",
        "status": "ringing" if case == "nonterminal" else "completed",
    }
    db = AsyncMock()
    db.get_telephony_webhook_run.return_value = run
    db.bind_verified_outbound_call.return_value = False
    monkeypatch.setattr(webhooks, "db_client", db)
    monkeypatch.setattr(webhooks.asyncio, "sleep", AsyncMock())
    if case == "racing_callback":
        db.get_telephony_webhook_run.return_value = SimpleNamespace(
            initial_context=run.initial_context, gathered_context={"call_id": "real"}
        )
        assert await webhook.verify_status(request, parsed)
        db.bind_verified_outbound_call.assert_awaited_once()
    else:
        with pytest.raises(HTTPException) as err:
            await webhook.verify_status(request, parsed)
        assert err.value.status_code == 503
        db.bind_verified_outbound_call.assert_not_awaited()
    assert provider.get_call_status.await_count == int(
        case
        in {
            "unconfirmed",
            "racing_callback",
            "wrong_destination",
            "wrong_id",
            "missing_destination",
        }
    )


@pytest.mark.parametrize(
    ("name", "field", "http_status", "body"),
    [
        ("vobiz", "hangup_url", 201, []),
        ("exotel", "StatusCallback", 200, {"Call": []}),
        ("exotel", "StatusCallback", 200, []),
        ("twilio", "StatusCallback", 201, None),
        ("plivo", "hangup_url", 201, {"call_uuids": "invalid"}),
        ("telnyx", "webhook_url", 200, {"data": None}),
        ("vonage", "event_url", 201, []),
    ],
)
async def test_malformed_success_keeps_attempt_only_on_status_url(
    name, field, http_status, body, monkeypatch
):
    from api.services.telephony.ws_auth import redact_token

    provider = registry.get(name).provider_cls(
        dict(
            from_numbers=["+918012345678"],
            auth_id="test",
            auth_token="test",
            account_sid="test",
            api_key="test",
            api_token="test",
            application_id="test",
            connection_id="test",
            private_key="test",
        )
    )
    if name == "vonage":
        monkeypatch.setattr(provider, "_generate_jwt", lambda: "test")
    response = MagicMock(status=http_status)
    response.text = AsyncMock(return_value=json.dumps(body))
    response.json = AsyncMock(return_value=body)
    session = MagicMock()
    session.post.return_value.__aenter__.return_value = response
    attempt = OutboundAttempt()
    with (
        patch("aiohttp.ClientSession") as http,
        patch(
            type(provider).__module__ + ".get_backend_endpoints",
            AsyncMock(return_value=("https://example.test", "wss://example.test")),
        ),
        pytest.raises(CallInitiationUncertainError),
    ):
        http.return_value.__aenter__.return_value = session
        await attempt.place(
            provider,
            workflow_run_id=10,
            workflow_id=7,
            organization_id=3,
            to_number="+919999999999",
            webhook_url="https://example.test/answer",
        )
    kwargs = session.post.call_args.kwargs
    payload = dict(kwargs.get("data") or kwargs["json"])
    url = payload.pop(field)
    if isinstance(url, list):
        url = url[0]
    params = parse_qs(urlsplit(url).query)
    assert params["attempt_token"] == [attempt.token]
    if name == "exotel":
        assert params["exotel_auth"] == [provider._status_callback_token(10)]
    assert attempt.token not in str(payload)
    assert attempt.token not in redact_token(url)


@pytest.mark.parametrize(
    "name, record",
    [
        (
            "vonage",
            {"uuid": "abc", "to": {"number": "15551234567"}, "status": "unanswered"},
        ),
        (
            "vonage",
            {"uuid": "abc", "to": {"number": "15551234567"}, "status": "rejected"},
        ),
        (
            "plivo",
            {
                "call_uuid": "abc",
                "to_number": "15551234567",
                "call_status": "completed",
            },
        ),
        (
            "telnyx",
            {
                "data": {
                    "call_control_id": "abc",
                    "to": "+15551234567",
                    "is_alive": False,
                }
            },
        ),
    ],
)
async def test_terminal_carrier_record_requires_exact_id_and_destination(name, record):
    provider = registry.get(name).provider_cls({})
    provider.get_call_status = AsyncMock(return_value=record)
    assert await provider.call_has_ended("abc")
    parsed = provider.parse_call_record(record)
    assert parsed.confirms("abc", "+15551234567")
    assert not parsed.confirms("xyz", "+15551234567")
    assert not parsed.confirms("abc", "+15551234568")


@pytest.mark.parametrize("direction", ["inbound", "outbound"])
async def test_shared_admission_only_enriches_inbound_callers(monkeypatch, direction):
    lookup = AsyncMock(return_value={"lead_first_name": "Ada"})
    monkeypatch.setattr(inbound_call, "inbound_lead_context", lookup)
    monkeypatch.setattr(inbound_call, "call_concurrency", AsyncMock())
    monkeypatch.setattr(
        inbound_call,
        "authorize_workflow_run_start",
        AsyncMock(return_value=SimpleNamespace(has_quota=True)),
    )
    db = AsyncMock()
    db.create_workflow_run.return_value = SimpleNamespace(id=34)
    workflow = SimpleNamespace(id=42, user_id=3, organization_id=5)
    call = inbound_call.InboundCall(
        "example",
        "carrier",
        {
            "caller_number": "+12025550143",
            "called_number": "+12025550144",
            "direction": direction,
        },
    )
    async with inbound_call.admit_inbound_call(db, workflow, 5, call):
        values = db.create_workflow_run.await_args.kwargs
        if direction == "inbound":
            lookup.assert_awaited_once_with(5, 42, "+12025550143")
            assert values["contact_phone"] == "+12025550143"
            assert values["initial_context"]["lead_first_name"] == "Ada"
        else:
            lookup.assert_not_awaited()
            assert values["contact_phone"] == "+12025550144"
            assert "lead_first_name" not in values["initial_context"]
