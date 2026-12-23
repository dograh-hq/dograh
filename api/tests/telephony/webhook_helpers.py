"""Webhook test doubles that exercise the shared provider guard."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from api.services.telephony import webhooks


@contextmanager
def mock_webhook_run(
    provider,
    *,
    call_id=None,
    run_id=123,
    workflow_id=7,
    organization_id=11,
    gathered_context=None,
    required_scope=(),
    attempt=None,
    config_id=None,
):
    if gathered_context is None:
        gathered_context = {"call_id": call_id} if call_id else {}
    run = SimpleNamespace(
        id=run_id,
        mode=provider.PROVIDER_NAME,
        initial_context={"provider": provider.PROVIDER_NAME},
        workflow_id=workflow_id,
        workflow=SimpleNamespace(organization_id=organization_id),
        gathered_context=gathered_context,
        logs={},
        is_completed=False,
    )

    if attempt is not None:
        run.extra = {"outbound_attempt_digest": attempt.digest}
        run.initial_context["telephony_configuration_id"] = config_id
        run.initial_context["called_number"] = "+919999999999"

    def resolve(expected, **filters):
        assert expected == run.mode
        assert filters.get("run_id") is not None or filters.get("call_id")
        for key in required_scope:
            assert filters.get(key) is not None, f"Missing webhook scope: {key}"
        for name, value in (
            ("run_id", run.id),
            ("workflow_id", run.workflow_id),
            ("organization_id", run.workflow.organization_id),
            ("call_id", run.gathered_context.get("call_id")),
        ):
            if filters.get(name) is not None and filters[name] != value:
                return None
        return run

    with (
        patch.object(
            webhooks.db_client,
            "get_telephony_webhook_run",
            AsyncMock(side_effect=resolve),
        ),
        patch.object(
            webhooks, "get_telephony_provider_for_run", AsyncMock(return_value=provider)
        ) as lookup,
    ):
        yield lookup
