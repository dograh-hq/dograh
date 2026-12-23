"""A new adapter gets the same lifecycle without provider-specific recovery."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.services.telephony import inbound_call
from api.services.telephony.base import (
    CallInitiationResult,
    CallInitiationUncertainError,
)
from api.services.telephony.outbound_call import OutboundAttempt


@pytest.mark.parametrize("supports_id", [True, False])
@pytest.mark.parametrize(
    "error", [TimeoutError, ConnectionResetError, asyncio.CancelledError]
)
async def test_interrupted_placement_keeps_capacity_and_records_deadline(
    supports_id, error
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
        )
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


async def test_outbound_rejection_is_distinct_from_a_missing_id():
    attempt = OutboundAttempt()
    db = AsyncMock()
    provider = SimpleNamespace(
        PROVIDER_NAME="example",
        initiate_call=AsyncMock(
            side_effect=[HTTPException(403), CallInitiationResult("", "queued")]
        ),
    )
    settings = dict(workflow_run_id=9, organization_id=5, config_id=2)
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
