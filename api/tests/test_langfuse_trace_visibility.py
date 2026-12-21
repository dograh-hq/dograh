"""Only traces in the organization's connected Langfuse project get run links."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import ValidationError

from api.enums import OrganizationConfigurationKey
from api.routes import organization, workflow
from api.schemas.workflow import WorkflowRunResponseSchema
from api.services.authz.context import AuthContext
from api.services.authz.permissions import permissions_for_role
from api.services.authz.redaction import redact_run, redact_runs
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
    lookup = AsyncMock(return_value=SimpleNamespace(value=legacy))
    monkeypatch.setattr(db, "get_configuration", lookup)
    save = AsyncMock()
    monkeypatch.setattr(db, "upsert_configuration", save)
    monkeypatch.setattr(organization, "resolve_destination", AsyncMock())
    monkeypatch.setattr(organization, "get_worker_sync_manager", lambda: AsyncMock())
    user = SimpleNamespace(selected_organization_id=ORG)

    await tracing_config.load_all_org_langfuse_credentials()
    assert exporter.has_org(ORG)
    lookup.return_value = None
    await tracing_config.handle_langfuse_sync(
        SimpleNamespace(action="delete", org_id=ORG)
    )
    assert not exporter.has_org(ORG)
    lookup.return_value = SimpleNamespace(value=legacy)
    await tracing_config.handle_langfuse_sync(
        SimpleNamespace(action="update", org_id=ORG)
    )
    assert exporter.has_org(ORG)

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
    # Simulate missed sync events in both directions. The worker disagrees
    # with the database about whether this organization is connected.
    exporter.register_org(ORG + 1, **CREDS)
    if not connected:
        exporter.register_org(ORG, **CREDS)
    lookup = AsyncMock(return_value=SimpleNamespace(value=CREDS) if connected else None)
    monkeypatch.setattr(workflow.db_client, "get_configuration", lookup)
    user = SimpleNamespace(id=17, selected_organization_id=ORG)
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
    model = WorkflowRunResponseSchema.model_validate(vars(run))
    listed = await redact_runs([model, model], context)
    for item in (detail, *listed):
        assert ("trace_url" in item.gathered_context) is visible
        assert item.gathered_context["call_id"] == "abc"
    assert run.gathered_context.get("trace_url") == url
    if role == "viewer" or url is None:
        lookup.assert_not_awaited()
    else:
        assert (
            lookup.await_count == 2
        )  # One for the detail and one for the entire list.
        lookup.assert_awaited_with(
            ORG, OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value
        )


async def test_lookup_failure_only_hides_links_and_is_cached_per_page(
    exporter, monkeypatch
):
    exporter.register_org(ORG, **CREDS)
    context = AuthContext(
        SimpleNamespace(), ORG, "analyst", permissions_for_role("analyst")
    )
    lookup = AsyncMock(side_effect=TimeoutError("sensitive database parameters"))
    monkeypatch.setattr(workflow.db_client, "get_configuration", lookup)
    run = {"gathered_context": {"call_id": "abc", "trace_url": ORG_URL}}
    expected = {"gathered_context": {"call_id": "abc"}}
    with patch.object(tracing_config.logger, "warning") as warning:
        assert await redact_run(run, context) == expected
    message, *args = warning.call_args.args
    logged = message.format(*args)
    assert "TimeoutError" in logged
    assert "sensitive database parameters" not in logged
    assert await redact_runs([run, run], context) == [expected, expected]
    assert lookup.await_count == 2
    assert run["gathered_context"]["trace_url"] == ORG_URL


async def test_connection_change_filters_links_without_worker_sync(
    exporter, monkeypatch
):
    exporter.register_org(ORG, **CREDS)
    next_url = ORG_URL.replace("/ours/", "/new/")
    context = AuthContext(
        SimpleNamespace(), ORG, "analyst", permissions_for_role("analyst")
    )
    lookup = AsyncMock(
        return_value=SimpleNamespace(value={**CREDS, "project_id": "new"})
    )
    monkeypatch.setattr(workflow.db_client, "get_configuration", lookup)
    runs = [
        {"gathered_context": {"trace_url": url}}
        for url in (ORG_URL, DEFAULT_URL, next_url)
    ]
    old, default, new = await redact_runs(runs, context)
    assert old["gathered_context"] == default["gathered_context"] == {}
    assert new["gathered_context"] == {"trace_url": next_url}
    lookup.assert_awaited_once()

    # A connection with the deployment project ID must not expose its links.
    lookup.return_value = SimpleNamespace(value={**CREDS, "project_id": "default"})
    assert all(
        not item["gathered_context"] for item in await redact_runs(runs, context)
    )


@pytest.mark.parametrize(
    "invalid", [{}, {"host": CREDS["host"]}, {"secret_key": " "}, "invalid"]
)
def test_incomplete_saved_connection_blocks_default_and_previous_exporters(
    exporter, invalid
):
    span = SimpleNamespace(attributes={"dograh.org_id": str(ORG)})
    exporter.register_org(ORG, **CREDS)
    tracing_config.apply_org_langfuse_credentials(ORG, invalid)
    assert exporter.is_blocked(ORG)
    assert tracing_config.get_trace_url(TRACE_ID, org_id=ORG) is None
    exporter.export([span])
    exporter._default_exporter.export.assert_not_called()
    tracing_config.OTLPSpanExporter.return_value.export.assert_not_called()
    tracing_config.apply_org_langfuse_credentials(ORG, CREDS)
    assert not exporter.is_blocked(ORG)
    exporter.export([span])
    tracing_config.OTLPSpanExporter.return_value.export.assert_called_once_with([span])


async def test_empty_saved_connection_remains_blocked_until_deleted(
    exporter, db_session
):
    user, _ = await db_session.get_or_create_user_by_provider_id("langfuse-test-user")
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        org_provider_id="langfuse-test-org", user_id=user.id
    )
    key = OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value
    await db_session.upsert_configuration(org.id, key, {})
    rows = await db_session.get_all_configurations_by_key(key)
    assert {"organization_id": org.id, "value": {}} in rows

    await tracing_config.load_all_org_langfuse_credentials()
    assert exporter.is_blocked(org.id)
    # A delayed delete event must not clear the block while the row exists.
    await tracing_config.handle_langfuse_sync(
        SimpleNamespace(action="delete", org_id=org.id)
    )
    assert exporter.is_blocked(org.id)
    await db_session.delete_configuration(org.id, key)
    await tracing_config.refresh_org_langfuse_credentials(org.id)
    assert not exporter.is_blocked(org.id)


async def test_removal_during_startup_wins_over_stale_snapshot(exporter, monkeypatch):
    db = workflow.db_client
    snapshot_read = asyncio.Event()
    resume = asyncio.Event()

    async def load_snapshot(key):
        snapshot_read.set()
        await resume.wait()
        return [{"organization_id": ORG, "value": CREDS}]

    monkeypatch.setattr(db, "get_all_configurations_by_key", load_snapshot)
    monkeypatch.setattr(db, "get_configuration", AsyncMock(return_value=None))
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(tracing_config.load_all_org_langfuse_credentials())
        await asyncio.wait_for(snapshot_read.wait(), timeout=2)
        tasks.create_task(
            tracing_config.handle_langfuse_sync(
                SimpleNamespace(org_id=ORG, action="delete")
            )
        )
        # Queue the deletion before letting the older snapshot finish loading.
        resume.set()
    assert not exporter.has_org(ORG)


def test_unregistered_org_keeps_internal_trace_for_post_call_analysis(exporter):
    exporter.register_org(ORG, **CREDS)
    tracing_config.apply_org_langfuse_credentials(ORG, None)

    assert tracing_config.get_trace_url(TRACE_ID, org_id=ORG) == DEFAULT_URL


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
    exporter.register_org(ORG, **CREDS)
    exporter.export([span])
    factory.return_value.export.assert_called_once_with([span])
    exporter.unregister_org(ORG)
    exporter.export([span])
    exporter._default_exporter.export.assert_called_once_with([span])
