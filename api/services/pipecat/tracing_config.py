import asyncio
import base64
import re

from loguru import logger
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import SpanProcessor
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from api.constants import (
    LANGFUSE_HOST,
    LANGFUSE_PROJECT_ID,
    LANGFUSE_PUBLIC_KEY,
    LANGFUSE_SECRET_KEY,
)
from api.utils.outbound_sessions import trace_exporter_options
from api.utils.url_security import Destination, parse_destination
from pipecat.utils.run_context import get_current_org_id
from pipecat.utils.tracing import langfuse_helpers
from pipecat.utils.tracing.setup import setup_tracing

_tracing_initialized = False
_org_routing_exporter = None
# Let changes received during startup run after the initial snapshot is installed.
_credential_sync_lock = asyncio.Lock()


def normalize_langfuse_host(host: str | None) -> str:
    """Reduce a configured Langfuse host to its bare origin.

    Users routinely paste a full trace-page URL
    (``https://cloud.langfuse.com/project/<id>/traces``) into the host field.
    Left as-is that yields a nonsense OTLP endpoint and traces never arrive, so
    everything past the origin is dropped.
    """
    if not host:
        return ""
    return re.split(r"/project/", host.strip().rstrip("/"))[0].rstrip("/")


class _OrgAttributeSpanProcessor(SpanProcessor):
    """Stamps each span with the current org_id from the async context var."""

    def on_start(self, span, parent_context=None):
        from pipecat.utils.run_context import get_current_org_id

        org_id = get_current_org_id()
        if org_id:
            span.set_attribute("dograh.org_id", str(org_id))

    def on_end(self, span):
        pass

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis=30000):
        return True


class _OrgRoutingExporter(SpanExporter):
    """Routes spans to org-specific or default Langfuse exporter.

    Spans with a ``dograh.org_id`` attribute whose org has registered
    credentials are forwarded to that org's exporter. Invalid connections
    drop their spans. Unconfigured organizations use the default exporter.
    """

    def __init__(self, default_exporter):
        self._default_exporter = default_exporter
        self._org_exporters = {}
        self._blocked_orgs: set[str] = set()
        self._org_hosts = {}
        self._org_project_ids = {}

    def is_blocked(self, org_id):
        return str(org_id) in self._blocked_orgs

    def get_org_host(self, org_id):
        return self._org_hosts.get(str(org_id))

    def get_org_project_id(self, org_id):
        return self._org_project_ids.get(str(org_id))

    def has_org(self, org_id):
        """Whether this org's spans are routed to its own Langfuse project."""
        return str(org_id) in self._org_exporters

    def register_org(self, org_id, host, public_key, secret_key, project_id=None):
        key = str(org_id)
        normalized_host = normalize_langfuse_host(host)
        auth = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        endpoint = f"{normalized_host}/api/public/otel/v1/traces"

        # The project ID can change independently of the exporter credentials.
        self._org_project_ids[key] = project_id

        # Skip if already registered with identical settings
        if key in self._org_exporters:
            existing = self._org_exporters[key]
            if (
                self._org_hosts.get(key) == normalized_host
                and getattr(existing, "_endpoint", None) == endpoint
                and existing._headers.get("Authorization") == f"Basic {auth}"
            ):
                return

        try:
            options = trace_exporter_options(endpoint)
        except ValueError:
            # Rejecting a configured destination must never opt an org into
            # the operator's project.
            self.block_org(org_id)
            logger.warning("Rejected Langfuse destination for org {}", org_id)
            return
        self._org_hosts[key] = normalized_host
        exporter = OTLPSpanExporter(
            endpoint=endpoint,
            headers={"Authorization": f"Basic {auth}"},
            **options,
        )
        previous = self._org_exporters.get(key)
        self._org_exporters[key] = exporter
        self._blocked_orgs.discard(key)
        if previous:
            previous.shutdown()
        logger.info(f"Registered OTEL exporter for org {org_id}")

    def block_org(self, org_id):
        """Drop spans until the saved connection is repaired or removed."""
        key = str(org_id)
        self._blocked_orgs.add(key)
        self._remove_exporter(key)

    def unregister_org(self, org_id):
        key = str(org_id)
        self._remove_exporter(key)
        self._blocked_orgs.discard(key)

    def _remove_exporter(self, key):
        exporter = self._org_exporters.pop(key, None)
        self._org_hosts.pop(key, None)
        self._org_project_ids.pop(key, None)
        if exporter:
            exporter.shutdown()
            logger.info(f"Unregistered OTEL exporter for org {key}")

    def export(self, spans):
        default_spans = []
        org_buckets = {}

        for span in spans:
            # Drop FastMCP and MCP SDK auto-instrumentation spans
            # (`tools/call <name>`, etc.) — our `@traced_tool` decorator
            # in `api/mcp_server/tracing.py` produces the spans we want. Keeping
            # both would just double every trace.
            scope = getattr(span, "instrumentation_scope", None)
            if scope is not None and scope.name in {"fastmcp", "mcp-python-sdk"}:
                continue

            org_id = span.attributes.get("dograh.org_id") if span.attributes else None
            if org_id and str(org_id) in self._org_exporters:
                org_buckets.setdefault(str(org_id), []).append(span)
            elif not self.is_blocked(org_id):
                default_spans.append(span)

        result = SpanExportResult.SUCCESS

        if default_spans and self._default_exporter:
            r = self._default_exporter.export(default_spans)
            if r != SpanExportResult.SUCCESS:
                result = r

        for oid, batch in org_buckets.items():
            exporter = self._org_exporters.get(oid)
            if exporter is None or self.is_blocked(oid):
                continue
            try:
                r = exporter.export(batch)
            except ValueError:
                # A DNS or policy failure at send time affects only this org.
                logger.warning("Rejected Langfuse export for org {}", oid)
                result = SpanExportResult.FAILURE
                continue
            if r != SpanExportResult.SUCCESS:
                result = r

        return result

    def shutdown(self):
        if self._default_exporter:
            self._default_exporter.shutdown()
        for exp in self._org_exporters.values():
            exp.shutdown()

    def force_flush(self, timeout_millis=30000):
        ok = True
        if self._default_exporter:
            ok = self._default_exporter.force_flush(timeout_millis) and ok
        for exp in self._org_exporters.values():
            ok = exp.force_flush(timeout_millis) and ok
        return ok


def ensure_tracing() -> bool:
    """Initialize OTEL tracing. Returns True once the routing exporter is set up.

    Installs an ``_OrgRoutingExporter`` so that spans can be routed to
    org-specific Langfuse projects at export time. Spans without a matching
    exporter (no env-var defaults, no registered org) are silently dropped, so
    this is safe to call unconditionally.

    Idempotent — safe to call from both the pipeline process and the ARQ worker.
    """
    global _tracing_initialized, _org_routing_exporter
    if _tracing_initialized:
        return True

    # Build the default exporter from env-var credentials (may be None)
    default_exporter = None
    if all([LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY]):
        langfuse_auth = base64.b64encode(
            f"{LANGFUSE_PUBLIC_KEY}:{LANGFUSE_SECRET_KEY}".encode()
        ).decode()
        default_exporter = OTLPSpanExporter(
            endpoint=f"{LANGFUSE_HOST}/api/public/otel/v1/traces",
            headers={"Authorization": f"Basic {langfuse_auth}"},
        )

    _org_routing_exporter = _OrgRoutingExporter(default_exporter)
    # Older Pipecat builds can opt into sharing via the process environment.
    if hasattr(langfuse_helpers, "set_trace_public_resolver"):
        langfuse_helpers.set_trace_public_resolver(lambda: False)
    setup_tracing(service_name="dograh-pipeline", exporter=_org_routing_exporter)

    # Add processor that stamps every span with the current org_id context var
    from opentelemetry import trace as otel_trace

    provider = otel_trace.get_tracer_provider()
    if hasattr(provider, "add_span_processor"):
        provider.add_span_processor(_OrgAttributeSpanProcessor())

    _tracing_initialized = True
    return True


def _connection_host(credentials: object) -> str | None:
    """Validate the saved connection without opening a network session."""
    if not isinstance(credentials, dict):
        return None
    for field in ("host", "public_key", "secret_key"):
        value = credentials.get(field)
        if not isinstance(value, str) or not value.strip():
            return None
    host = normalize_langfuse_host(credentials["host"])
    try:
        parse_destination(host, Destination.HTTP)
    except ValueError:
        return None
    return host


async def _saved_credentials(organization_id: int) -> dict | None:
    from api.db import db_client
    from api.enums import OrganizationConfigurationKey

    config = await db_client.get_configuration(
        organization_id, OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value
    )
    # Only a missing row means the organization has no connection.
    return None if config is None else (config.value or {})


async def get_org_trace_prefix(organization_id: int) -> str | None:
    """Read the current link destination independently of worker sync events."""
    try:
        credentials = await _saved_credentials(organization_id)
    except Exception as exc:
        # An optional link must not break a run response or webhook. Never
        # substitute cached credentials if the saved destination is unknown.
        # Exception messages can contain database parameters.
        logger.warning(
            "Could not load Langfuse settings for org {} ({}), hiding trace links",
            organization_id,
            type(exc).__name__,
        )
        return None
    host = _connection_host(credentials)
    if not host or not credentials:
        return None
    project_id = credentials.get("project_id")
    if not isinstance(project_id, str) or not project_id.strip():
        return None
    if (
        host == normalize_langfuse_host(LANGFUSE_HOST)
        and project_id == LANGFUSE_PROJECT_ID
    ):
        return None
    return f"{host}/project/{project_id}/traces/"


def filter_trace_url(gathered: dict | None, prefix: str | None = None) -> dict | None:
    """Keep only validated organization links, leaving the stored trace for QA."""
    if not gathered or "trace_url" not in gathered:
        return gathered
    url = gathered["trace_url"]
    if (
        prefix
        and isinstance(url, str)
        and url.startswith(prefix)
        and re.fullmatch(r"[a-fA-F0-9]{32}", url[len(prefix) :])
    ):
        return gathered
    visible = gathered.copy()
    del visible["trace_url"]
    return visible


def apply_org_langfuse_credentials(org_id, credentials: dict | None):
    """Keep the org's exporter in sync with its stored Langfuse credentials."""
    if not ensure_tracing():
        return
    if credentials is None:
        _org_routing_exporter.unregister_org(org_id)
        return

    host = _connection_host(credentials)
    if not host:
        _org_routing_exporter.block_org(org_id)
        logger.warning("Invalid Langfuse connection for org {}, dropping spans", org_id)
        return

    # Legacy projects can still receive spans without a project-scoped link.
    _org_routing_exporter.register_org(
        org_id,
        host,
        credentials["public_key"],
        credentials["secret_key"],
        project_id=credentials.get("project_id"),
    )


async def load_all_org_langfuse_credentials():
    """Load organization exporters before any pipeline runs."""
    if not ensure_tracing():
        return

    from api.db import db_client
    from api.enums import OrganizationConfigurationKey

    async with _credential_sync_lock:
        configs = await db_client.get_all_configurations_by_key(
            OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value,
        )
        for config in configs:
            apply_org_langfuse_credentials(
                config["organization_id"], config["value"] or {}
            )
    logger.info(f"Loaded Langfuse credentials for {len(configs)} org(s)")


async def refresh_org_langfuse_credentials(organization_id: int):
    """Apply the current row even if a credential change event was missed."""
    apply_org_langfuse_credentials(
        organization_id, await _saved_credentials(organization_id)
    )


async def handle_langfuse_sync(event):
    """Re-read saved state on every change, including a delayed delete event."""
    async with _credential_sync_lock:
        await refresh_org_langfuse_credentials(event.org_id)


def build_remote_parent_context(trace_id: str | None, span_id: str | None = None):
    """Build an OTEL context whose active span carries ``trace_id``.

    Spans started under the returned context join the Langfuse trace identified
    by ``trace_id`` (Langfuse groups observations by trace id), even when that
    trace was exported earlier by another process. With ``span_id`` they nest
    under that span; without it the parent is a non-existent placeholder, so
    they attach at the trace root.

    This is the shared primitive behind post-call QA tracing, post-call
    extraction and text-chat trace stitching. Returns the context, or ``None``
    when tracing is unavailable or an id is missing/invalid.
    """
    if not trace_id:
        return None
    if not ensure_tracing():
        return None
    try:
        from opentelemetry.trace import (
            NonRecordingSpan,
            SpanContext,
            TraceFlags,
            set_span_in_context,
        )

        parent_span_context = SpanContext(
            trace_id=int(trace_id, 16),
            span_id=int(span_id, 16) if span_id else 0x1,
            is_remote=True,
            trace_flags=TraceFlags(0x01),
        )
        return set_span_in_context(NonRecordingSpan(parent_span_context))
    except Exception as e:
        logger.warning(
            f"Failed to build remote parent context for trace {trace_id}: {e}"
        )
        return None


def get_trace_url(trace_id: str, org_id=None) -> str | None:
    """Build a Langfuse trace URL, using org-specific host when available.

    Langfuse v4 dropped the trace entity, and with it the ``/trace/<id>``
    shortcut that resolved the project server-side — it 404s for anything
    ingested after the v4 cutover. The project-scoped URL is the durable form,
    so it is used whenever the project id is known. Without one (unreachable
    Langfuse, rejected keys, or a host still on v3, where the legacy form is
    the correct one) the old shortcut is kept.
    """
    if org_id is None:
        org_id = get_current_org_id()

    host = None
    project_id = None
    if org_id and _org_routing_exporter:
        if _org_routing_exporter.is_blocked(org_id):
            return None
        host = _org_routing_exporter.get_org_host(str(org_id))
        if host:
            project_id = _org_routing_exporter.get_org_project_id(str(org_id))
    if not host:
        host = normalize_langfuse_host(LANGFUSE_HOST)
        project_id = LANGFUSE_PROJECT_ID
    if not host:
        return None

    if project_id:
        return f"{host}/project/{project_id}/traces/{trace_id}"
    return f"{host}/trace/{trace_id}"
