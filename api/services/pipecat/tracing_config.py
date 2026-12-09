import base64
import json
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
from pipecat.utils.run_context import get_current_org_id
from pipecat.utils.tracing.langfuse_helpers import (
    set_trace_public_resolver,
    traces_public_from_env,
)
from pipecat.utils.tracing.setup import setup_tracing

_tracing_initialized = False
_org_routing_exporter = None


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


# Span attribute pipecat sets for each billable unit -> (usage name, converter).
# Langfuse only takes whole-number usage quantities and ignores decimals, so
# STT seconds are sent as whole milliseconds. Prices are applied in Langfuse,
# so only the quantities are sent.
_USAGE_ATTRIBUTES = {
    "metrics.audio_seconds": ("audio_ms", lambda seconds: round(seconds * 1000)),
    "metrics.character_count": ("character_count", round),
}
_USAGE_DETAILS_KEY = "langfuse.observation.usage_details"


class _SpanWithAttributes:
    """Read-only view of an ended span with a different attribute mapping.

    Ended SDK spans reject attribute writes, and the OTLP encoder only reads
    from the span, so a delegating view is enough to export extra attributes.
    """

    def __init__(self, span, attributes):
        self._span = span
        self._attributes = attributes

    @property
    def attributes(self):
        return self._attributes

    def __getattr__(self, name):
        return getattr(self._span, name)


def with_usage_details(span):
    """Return ``span`` with STT/TTS quantities reported as Langfuse usage.

    Spans that report no billable quantity, or that already carry
    ``langfuse.observation.usage_details``, are returned unchanged.
    """
    attributes = span.attributes
    if not attributes or _USAGE_DETAILS_KEY in attributes:
        return span

    usage = {}
    for attribute, (usage_name, convert) in _USAGE_ATTRIBUTES.items():
        value = attributes.get(attribute)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            usage[usage_name] = convert(value)
    if not usage:
        return span

    return _SpanWithAttributes(
        span, {**attributes, _USAGE_DETAILS_KEY: json.dumps(usage)}
    )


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
    credentials are forwarded to that org's exporter.  All other spans
    go to the default exporter (env-var credentials).
    """

    def __init__(self, default_exporter):
        self._default_exporter = default_exporter
        self._org_exporters = {}
        self._org_hosts = {}
        self._org_project_ids = {}
        self._org_traces_public = {}

    def get_org_host(self, org_id):
        return self._org_hosts.get(str(org_id))

    def get_org_project_id(self, org_id):
        return self._org_project_ids.get(str(org_id))

    def has_org(self, org_id):
        """Whether this org's spans are routed to its own Langfuse project."""
        return str(org_id) in self._org_exporters

    def is_org_traces_public(self, org_id):
        """The visibility this org chose for its own project. Private unless set."""
        return self._org_traces_public.get(str(org_id), False)

    def register_org(
        self, org_id, host, public_key, secret_key, project_id=None, traces_public=False
    ):
        key = str(org_id)
        normalized_host = normalize_langfuse_host(host)
        auth = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        endpoint = f"{normalized_host}/api/public/otel/v1/traces"

        # Kept even when the exporter itself is unchanged, so a project id
        # resolved on a later pass still lands.
        if project_id:
            self._org_project_ids[key] = project_id

        # Same reason, and more pressing: visibility is the one setting an org
        # changes on its own, without touching the credentials that decide
        # whether the exporter below is rebuilt.
        self._org_traces_public[key] = bool(traces_public)

        # Skip if already registered with identical settings
        if key in self._org_exporters:
            existing = self._org_exporters[key]
            if (
                self._org_hosts.get(key) == normalized_host
                and getattr(existing, "_endpoint", None) == endpoint
                and existing._headers.get("Authorization") == f"Basic {auth}"
            ):
                return
            # Credentials changed — shut down the old exporter
            logger.info(f"Updating OTEL exporter for org {org_id}")
            existing.shutdown()

        self._org_hosts[key] = normalized_host
        exporter = OTLPSpanExporter(
            endpoint=endpoint,
            headers={"Authorization": f"Basic {auth}"},
        )
        self._org_exporters[key] = exporter
        logger.info(f"Registered OTEL exporter for org {org_id}")

    def unregister_org(self, org_id):
        key = str(org_id)
        exporter = self._org_exporters.pop(key, None)
        self._org_hosts.pop(key, None)
        self._org_project_ids.pop(key, None)
        self._org_traces_public.pop(key, None)
        if exporter:
            exporter.shutdown()
            logger.info(f"Unregistered OTEL exporter for org {org_id}")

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

            span = with_usage_details(span)
            org_id = span.attributes.get("dograh.org_id") if span.attributes else None
            if org_id and str(org_id) in self._org_exporters:
                org_buckets.setdefault(str(org_id), []).append(span)
            else:
                default_spans.append(span)

        result = SpanExportResult.SUCCESS

        if default_spans and self._default_exporter:
            r = self._default_exporter.export(default_spans)
            if r != SpanExportResult.SUCCESS:
                result = r

        for oid, batch in org_buckets.items():
            r = self._org_exporters[oid].export(batch)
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


def _resolve_trace_public() -> bool:
    """Decide the visibility of the span being started, from its destination.

    Deliberately mirrors the routing rule in ``_OrgRoutingExporter.export`` so
    the two can never disagree: an org whose own Langfuse credentials are
    registered gets the visibility it chose in the UI, and every other span —
    all of them bound for the env-configured project — follows
    ``LANGFUSE_TRACES_PUBLIC``.

    Routing reads ``dograh.org_id``, stamped from this same context var by
    ``_OrgAttributeSpanProcessor.on_start``, so both see one org id per span.
    """
    org_id = get_current_org_id()
    if org_id and _org_routing_exporter and _org_routing_exporter.has_org(org_id):
        return _org_routing_exporter.is_org_traces_public(org_id)
    return traces_public_from_env()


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
    setup_tracing(service_name="dograh-pipeline", exporter=_org_routing_exporter)

    # Spans fan out to per-org Langfuse projects, so trace visibility can't come
    # from a single env flag — see _resolve_trace_public.
    set_trace_public_resolver(_resolve_trace_public)

    # Add processor that stamps every span with the current org_id context var
    from opentelemetry import trace as otel_trace

    provider = otel_trace.get_tracer_provider()
    if hasattr(provider, "add_span_processor"):
        provider.add_span_processor(_OrgAttributeSpanProcessor())

    _tracing_initialized = True
    return True


def register_org_langfuse_credentials(
    org_id, host, public_key, secret_key, project_id=None, traces_public=False
):
    """Register or update org-specific Langfuse credentials for span routing.

    Safe to call multiple times — updates credentials if they changed. A missing
    ``project_id`` only degrades the trace URL to the legacy form; spans still
    export, so it is not treated as a registration failure.

    ``traces_public`` is the org's own choice, made in Platform Settings; it
    governs only the traces landing in that org's project.
    """
    if not ensure_tracing():
        return
    if not all([host, public_key, secret_key]):
        logger.warning(
            f"Incomplete Langfuse credentials for org {org_id}, skipping registration"
        )
        return
    if not project_id:
        logger.warning(
            f"No Langfuse project_id configured for org {org_id}; trace links will "
            "use the legacy /trace/<id> form, which 404s on Langfuse v4"
        )
    _org_routing_exporter.register_org(
        org_id,
        host,
        public_key,
        secret_key,
        project_id=project_id,
        traces_public=traces_public,
    )


def unregister_org_langfuse_credentials(org_id):
    """Remove org-specific Langfuse credentials. Spans will fall back to the default exporter."""
    if not ensure_tracing():
        return
    _org_routing_exporter.unregister_org(org_id)


async def load_all_org_langfuse_credentials():
    """Load Langfuse credentials for all orgs at startup.

    Called once during app lifespan so that org-specific exporters are ready
    before any pipeline runs, without per-call DB lookups.
    """
    if not ensure_tracing():
        return

    from api.db import db_client
    from api.enums import OrganizationConfigurationKey

    configs = await db_client.get_all_configurations_by_key(
        OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value,
    )
    for config in configs:
        org_id = config["organization_id"]
        value = config["value"]
        register_org_langfuse_credentials(
            org_id=org_id,
            host=value.get("host"),
            public_key=value.get("public_key"),
            secret_key=value.get("secret_key"),
            project_id=value.get("project_id"),
            traces_public=value.get("traces_public", False),
        )
    logger.info(f"Loaded Langfuse credentials for {len(configs)} org(s)")


async def handle_langfuse_sync(event):
    """Worker sync handler: refresh a single org's Langfuse exporter from DB."""
    from api.db import db_client
    from api.enums import OrganizationConfigurationKey

    org_id = event.org_id

    logger.info(
        f"handle_langfuse_sync for org_id: {event.org_id} action: {event.action}"
    )

    if event.action == "delete":
        unregister_org_langfuse_credentials(org_id)
        return

    config = await db_client.get_configuration(
        org_id, OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value
    )
    if config and config.value:
        register_org_langfuse_credentials(
            org_id=org_id,
            host=config.value.get("host"),
            public_key=config.value.get("public_key"),
            secret_key=config.value.get("secret_key"),
            project_id=config.value.get("project_id"),
            traces_public=config.value.get("traces_public", False),
        )
    else:
        # Credentials were saved then deleted before we got the event
        unregister_org_langfuse_credentials(org_id)


def build_remote_parent_context(trace_id: str | None):
    """Build an OTEL context whose active span carries ``trace_id``.

    Spans started under the returned context join the Langfuse trace identified
    by ``trace_id`` (Langfuse groups observations by trace id). The parent span
    id is a non-existent placeholder, so spans created under it attach at the
    trace root rather than nesting under a real parent span.

    This is the shared primitive behind both post-call QA tracing and text-chat
    trace stitching. Returns the context, or ``None`` when tracing is
    unavailable or ``trace_id`` is missing/invalid.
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
            span_id=0x1,
            is_remote=True,
            trace_flags=TraceFlags(0x01),
        )
        return set_span_in_context(NonRecordingSpan(parent_span_context))
    except Exception as e:
        logger.warning(
            f"Failed to build remote parent context for trace {trace_id}: {e}"
        )
        return None


def emit_usage_observation(
    trace_id: str | None, name: str, model: str, usage: dict[str, int]
) -> bool:
    """Add a priced-by-Langfuse observation to an existing trace.

    Used for post-call usage the pipeline does not measure itself (e.g. the
    telephony carrier's billed minutes). ``usage`` quantities must be whole
    numbers; Langfuse applies the price from the model definition matching
    ``model``. Returns True when the span was created.
    """
    parent_ctx = build_remote_parent_context(trace_id)
    if parent_ctx is None:
        return False
    try:
        from opentelemetry import trace as otel_trace

        tracer = otel_trace.get_tracer("pipecat")
        with tracer.start_as_current_span(name, context=parent_ctx) as span:
            span.set_attribute("langfuse.observation.type", "generation")
            span.set_attribute("langfuse.observation.model.name", model)
            span.set_attribute(_USAGE_DETAILS_KEY, json.dumps(usage))
        return True
    except Exception as e:
        logger.warning(f"Failed to emit usage observation '{name}': {e}")
        return False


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
