"""Only traces in the organization's connected Langfuse project get run links."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import ValidationError

from api.routes import organization, workflow
from api.schemas.workflow import WorkflowRunResponseSchema
from api.services.authz.context import AuthContext
from api.services.authz.permissions import permissions_for_role
from api.services.authz.redaction import redact_runs
from api.services.pipecat import tracing_config

ORG = 42
CREDS = {
    "host": "https://langfuse.example.com",
    "public_key": "pk-lf-test",
    "secret_key": "sk-lf-test",
    "project_id": "ours",
}
TRACE_ID = "ab" * 16
ORG_URL = f"{CREDS['host']}/project/ours/traces/{TRACE_ID}"
DEFAULT_URL = f"{CREDS['host']}/project/default/traces/{TRACE_ID}"


@pytest.fixture
def exporter(monkeypatch):
    routing = tracing_config._OrgRoutingExporter(default_exporter=Mock())
    monkeypatch.setattr(tracing_config, "_org_routing_exporter", routing)
    monkeypatch.setattr(tracing_config, "_tracing_initialized", True)
    monkeypatch.setattr(tracing_config, "LANGFUSE_HOST", CREDS["host"])
    monkeypatch.setattr(tracing_config, "LANGFUSE_PROJECT_ID", "default")
    monkeypatch.setattr(tracing_config, "OTLPSpanExporter", Mock())
    return routing


def test_tracing_disables_sharing_on_older_pipecat_builds(monkeypatch):
    monkeypatch.setattr(tracing_config, "_tracing_initialized", False)
    monkeypatch.setattr(tracing_config, "_org_routing_exporter", None)
    monkeypatch.setattr(tracing_config, "LANGFUSE_HOST", None)
    with (
        patch.object(
            tracing_config.langfuse_helpers, "set_trace_public_resolver", create=True
        ) as install,
        patch.object(tracing_config, "setup_tracing"),
        patch("opentelemetry.trace.get_tracer_provider"),
    ):
        tracing_config.ensure_tracing()
        (resolver,) = install.call_args.args
        assert resolver() is False


async def test_legacy_sharing_choice_is_ignored_on_load_sync_and_save(
    exporter, monkeypatch
):
    legacy = {**CREDS, "traces_public": True}
    db = organization.db_client
    monkeypatch.setattr(
        db,
        "get_all_configurations_by_key",
        AsyncMock(return_value=[{"organization_id": ORG, "value": legacy}]),
    )
    monkeypatch.setattr(
        db, "get_configuration", AsyncMock(return_value=SimpleNamespace(value=legacy))
    )
    monkeypatch.setattr(db, "get_configuration_value", AsyncMock(return_value=legacy))
    save = AsyncMock()
    monkeypatch.setattr(db, "upsert_configuration", save)
    monkeypatch.setattr(organization, "resolve_destination", AsyncMock())
    monkeypatch.setattr(organization, "get_worker_sync_manager", lambda: AsyncMock())
    user = SimpleNamespace(selected_organization_id=ORG)

    await tracing_config.load_all_org_langfuse_credentials()
    assert tracing_config.is_org_trace_url(ORG, ORG_URL)
    await tracing_config.handle_langfuse_sync(
        SimpleNamespace(action="delete", org_id=ORG)
    )
    assert not tracing_config.is_org_trace_url(ORG, ORG_URL)
    await tracing_config.handle_langfuse_sync(
        SimpleNamespace(action="update", org_id=ORG)
    )
    assert tracing_config.is_org_trace_url(ORG, ORG_URL)

    response = await organization.get_langfuse_credentials(user)
    assert "traces_public" not in response.model_dump()
    await organization.save_langfuse_credentials(
        organization.LangfuseCredentialsRequest(**legacy), user
    )
    assert save.await_args.args[2] == CREDS


@pytest.mark.parametrize("field", ["public_key", "secret_key", "project_id"])
def test_blank_credentials_do_not_enable_traces(exporter, field):
    incomplete = {**CREDS, field: " "}
    with pytest.raises(ValidationError):
        organization.LangfuseCredentialsRequest(**incomplete)
    if field != "project_id":
        exporter.register_org(ORG, **CREDS)
        tracing_config.apply_org_langfuse_credentials(ORG, incomplete)
        assert not exporter.has_org(ORG)


@pytest.mark.parametrize(
    "connected,role,url,visible",
    [
        (False, "admin", DEFAULT_URL, False),
        (False, "admin", ORG_URL, False),
        (True, "analyst", ORG_URL, True),
        (True, "viewer", ORG_URL, False),
        (True, "admin", DEFAULT_URL, False),
        (True, "admin", ORG_URL.replace("ours", "old-project"), False),
        (True, "admin", ORG_URL.replace("example.com", "other.com"), False),
        (True, "admin", "javascript:alert(1)", False),
        (True, "admin", None, False),
    ],
)
async def test_run_detail_and_list_filter_trace_links(
    exporter, monkeypatch, connected, role, url, visible
):
    exporter.register_org(ORG + 1, **CREDS)
    if connected:
        exporter.register_org(ORG, **CREDS)
    user = SimpleNamespace(selected_organization_id=ORG)
    context = AuthContext(user, ORG, role, permissions_for_role(role))
    gathered = {"call_id": "abc"}
    if url:
        gathered["trace_url"] = url
    run = SimpleNamespace(
        id=5,
        workflow_id=7,
        name="test",
        mode="twilio",
        is_completed=True,
        created_at="2026-01-01T00:00:00Z",
        definition_id=1,
        call_type="outbound",
        public_access_token=None,
        transcript_url=None,
        recording_url=None,
        extra={},
        usage_info=None,
        cost_info=None,
        initial_context={},
        gathered_context=gathered,
        logs=None,
        annotations=None,
    )
    monkeypatch.setattr(
        workflow.db_client, "get_workflow_run", AsyncMock(return_value=run)
    )
    detail = WorkflowRunResponseSchema.model_validate(
        await workflow.get_workflow_run(7, 5, user, context)
    )
    [listed] = redact_runs(
        [WorkflowRunResponseSchema.model_validate(vars(run))], context
    )
    for item in (detail, listed):
        assert item.langfuse_trace_url == (url if visible else None)
        assert ("trace_url" in item.gathered_context) is visible
        assert item.gathered_context["call_id"] == "abc"
    assert run.gathered_context.get("trace_url") == url


def test_project_change_hides_previous_run_links_even_with_the_same_keys(exporter):
    exporter.register_org(ORG, **CREDS)
    assert tracing_config.is_org_trace_url(ORG, ORG_URL)
    exporter.register_org(ORG, **{**CREDS, "project_id": "new"})
    assert not tracing_config.is_org_trace_url(ORG, ORG_URL)
    assert tracing_config.is_org_trace_url(ORG, ORG_URL.replace("/ours/", "/new/"))


def test_unregistered_org_keeps_internal_trace_for_post_call_analysis(exporter):
    exporter.register_org(ORG, **CREDS)
    tracing_config.apply_org_langfuse_credentials(ORG, None)

    assert tracing_config.get_trace_url(TRACE_ID, org_id=ORG) == DEFAULT_URL
    assert not tracing_config.is_org_trace_url(ORG, ORG_URL)
    assert not tracing_config.is_org_trace_url(ORG, DEFAULT_URL)


def test_blocked_org_never_inherits_default_export_or_link(exporter, monkeypatch):
    monkeypatch.setattr("api.utils.url_security.DEPLOYMENT_MODE", "saas")
    span = SimpleNamespace(attributes={"dograh.org_id": str(ORG)})
    factory = tracing_config.OTLPSpanExporter
    exporter.register_org(ORG, **CREDS)
    exporter.register_org(ORG, **{**CREDS, "host": "file:///invalid"})
    factory.return_value.shutdown.assert_called_once()
    exporter.export([span])
    exporter._default_exporter.export.assert_not_called()
    assert tracing_config.get_trace_url(TRACE_ID, org_id=ORG) is None
    assert not tracing_config.is_org_trace_url(ORG, ORG_URL)
    exporter.register_org(ORG, **CREDS)
    exporter.export([span])
    factory.return_value.export.assert_called_once_with([span])
    exporter.unregister_org(ORG)
    exporter.export([span])
    exporter._default_exporter.export.assert_called_once_with([span])
