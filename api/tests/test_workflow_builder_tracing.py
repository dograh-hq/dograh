import asyncio
import json
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from api.mcp_server import tracing as mcp_tracing
from api.mcp_server.auth import authenticate_mcp_request, builder_mcp_user
from api.schemas.workflow_builder import BuilderTurnRequest
from api.services.observability.trace_payloads import trace_json
from api.services.workflow import builder
from api.services.workflow.builder_runtime import tracing


@pytest.fixture(name="captured_traces")
def _captured_traces(monkeypatch):
    exporter = InMemorySpanExporter()
    from api.services.pipecat.tracing_config import _OrgAttributeSpanProcessor

    provider = TracerProvider()
    provider.add_span_processor(_OrgAttributeSpanProcessor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        tracing, "_TRACER", provider.get_tracer("dograh.workflow_builder")
    )
    monkeypatch.setattr(mcp_tracing, "_TRACER", provider.get_tracer("dograh.mcp"))
    yield exporter
    provider.shutdown()


@pytest.fixture(name="conversation")
def _conversation(monkeypatch):
    """The stored conversation a turn reads its trace context from."""
    row = {"id": str(uuid4()), "turn_trace": None}

    async def get(conversation_id, **scope):
        return dict(row) if conversation_id == row["id"] else None

    async def update(conversation_id, *, organization_id, user_id, **fields):
        row.update(fields)
        return dict(row)

    monkeypatch.setattr(builder.db_client, "get_builder_conversation", get)
    monkeypatch.setattr(builder.db_client, "update_builder_conversation", update)
    return row


@pytest.fixture(autouse=True)
def _no_stored_conversation(monkeypatch):
    # Turns in this module run without a database unless a test stores a row.
    monkeypatch.setattr(
        builder.db_client, "get_builder_conversation", AsyncMock(return_value=None)
    )


@pytest.mark.asyncio
async def test_concurrent_tool_calls_join_scoped_turns_and_keep_full_previews(
    captured_traces,
):
    payload = {"valid": True, "code": "some workflow source " * 1000}

    @mcp_tracing.traced_tool
    async def preview():
        user = await authenticate_mcp_request()
        await asyncio.sleep(0)
        return {**payload, "org": user.selected_organization_id}

    session_id = uuid4()

    async def run(org):
        user = SimpleNamespace(id=5, selected_organization_id=org)
        with tracing.builder_trace(
            user=user, session_id=session_id, operation="turn", input={}
        ):
            token = builder_mcp_user.set(user)
            try:
                assert (await preview())["org"] == org
            finally:
                builder_mcp_user.reset(token)
        assert tracing.current_builder_trace.get() is None

    await asyncio.gather(run(1), run(2))
    spans = captured_traces.get_finished_spans()
    roots = {
        span.context.trace_id: span
        for span in spans
        if span.name == "workflow_builder.turn"
    }
    assert len(roots) == 2
    children = [span for span in spans if span.name == "mcp.preview"]
    assert len(children) == 2
    for child in children:
        root = roots[child.context.trace_id]
        assert child.parent.span_id == root.context.span_id
        assert child.attributes["session.id"] == root.attributes["session.id"]
        assert child.attributes["user.id"] == "5"
        assert (
            child.attributes["mcp.org_id"]
            == root.attributes["langfuse.observation.metadata.dograh_organization_id"]
        )
        assert (
            json.loads(child.attributes["langfuse.observation.output"])["code"]
            == payload["code"]
        )
        assert "langfuse.trace.name" not in child.attributes
        assert child.attributes["dograh.org_id"] == root.attributes["dograh.org_id"]
    assert len({root.attributes["session.id"] for root in roots.values()}) == 2


@pytest.mark.asyncio
async def test_external_mcp_keeps_its_own_root(captured_traces):
    @mcp_tracing.traced_tool
    async def external():
        return {"valid": False, "error": "Fix the graph"}

    with tracing._TRACER.start_as_current_span("unrelated") as parent:
        await external()
    child = next(
        s for s in captured_traces.get_finished_spans() if s.name == "mcp.external"
    )
    assert child.parent is None
    assert child.context.trace_id != parent.get_span_context().trace_id
    assert child.attributes["langfuse.observation.level"] == "WARNING"


@pytest.mark.asyncio
async def test_sse_error_marks_root_failed(captured_traces, monkeypatch):
    monkeypatch.setattr(
        builder,
        "local_step",
        AsyncMock(side_effect=RuntimeError("private-upstream-body")),
    )
    events = [
        e
        async for e in builder.builder_turn(
            SimpleNamespace(id=1, selected_organization_id=2),
            uuid4(),
            BuilderTurnRequest(request_id=uuid4(), message="Build an agent"),
        )
    ]
    assert events[-1]["type"] == "error"
    (root,) = captured_traces.get_finished_spans()
    assert root.status.status_code == trace.StatusCode.ERROR
    assert root.attributes["builder.outcome"] == "error"
    assert "private-upstream-body" not in str(root.attributes)
    assert not root.events
    assert tracing.current_builder_trace.get() is None
    assert builder_mcp_user.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_disconnect_closes_span_and_resets_context(
    captured_traces, monkeypatch, cancel
):
    entered = asyncio.Event()

    async def wait(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(builder, "local_step", wait)

    async def consume():
        async with aclosing(
            builder.builder_turn(
                SimpleNamespace(id=1, selected_organization_id=2),
                uuid4(),
                BuilderTurnRequest(request_id=uuid4(), message="Build an agent"),
            )
        ) as events:
            assert (await anext(events))["type"] == "status"
            if cancel:
                await anext(events)
        assert tracing.current_builder_trace.get() is None
        assert builder_mcp_user.get() is None

    task = asyncio.create_task(consume())
    if cancel:
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    (root,) = captured_traces.get_finished_spans()
    assert root.attributes["builder.outcome"] == "cancelled"
    assert root.end_time is not None


def test_oversized_trace_payload_is_valid_json_with_explicit_truncation():
    data = json.loads(trace_json({"code": "x" * 300_000}))
    assert data["truncated"] is True
    assert data["original_chars"] > 300_000
    assert len(data["preview"]) == 32_000


def test_exporter_filters_sdk_noise_but_keeps_authoring_spans():
    from unittest.mock import Mock

    from opentelemetry.sdk.trace.export import SpanExportResult

    from api.services.pipecat.tracing_config import _OrgRoutingExporter

    destination = Mock()
    destination.export.return_value = SpanExportResult.SUCCESS
    spans = [
        SimpleNamespace(instrumentation_scope=SimpleNamespace(name=name), attributes={})
        for name in (
            "fastmcp",
            "mcp-python-sdk",
            "dograh.mcp",
            "dograh.workflow_builder",
        )
    ]
    assert _OrgRoutingExporter(destination).export(spans) == SpanExportResult.SUCCESS
    destination.export.assert_called_once_with(spans[2:])


@pytest.mark.parametrize("status_code", [409, 422])
def test_expected_rejections_are_warnings_and_restore_org_context(
    captured_traces, status_code
):
    from fastapi import HTTPException
    from pipecat.utils.run_context import get_current_org_id, org_id_var

    token = org_id_var.set("previous-org")
    try:
        with pytest.raises(HTTPException):
            with tracing.builder_trace(
                user=SimpleNamespace(id=3, selected_organization_id=7),
                session_id=uuid4(),
                operation="save",
                input={},
            ):
                assert get_current_org_id() == "7"
                raise HTTPException(status_code, "Review the latest checkpoint")
        assert get_current_org_id() == "previous-org"
        span = captured_traces.get_finished_spans()[-1]
        assert span.attributes["langfuse.observation.level"] == "WARNING"
        assert span.attributes["builder.status_code"] == status_code
        assert span.status.status_code.name == "UNSET"
    finally:
        org_id_var.reset(token)


@pytest.mark.asyncio
async def test_answers_approvals_and_recoveries_join_the_trace_their_message_opened(
    captured_traces, conversation, monkeypatch
):
    user = SimpleNamespace(id=1, selected_organization_id=2)
    session_id = conversation["id"]
    idle = {"id": session_id, "checkpoint": "idle", "pending": []}
    plan = {"id": "plan", "kind": "plan_approval"}

    async def turn(steps, **request):
        monkeypatch.setattr(builder, "local_step", AsyncMock(side_effect=steps))
        events = [
            event
            async for event in builder.builder_turn(
                user, session_id, BuilderTurnRequest(request_id=uuid4(), **request)
            )
        ]
        assert events[-1]["type"] == "done", events
        return captured_traces.get_finished_spans()[-1]

    message = await turn([idle], message="Build an agent")
    assert message.parent is None
    assert conversation["turn_trace"] == tracing.trace_parent(message)
    approval = await turn(
        [{**idle, "pending": [plan]}, idle],
        approval={"interrupt_id": "plan", "decision": "approve", "brief_revision": 1},
    )
    recovery = await turn([idle], checkpoint="idle")
    for joined in (approval, recovery):
        assert joined.context.trace_id == message.context.trace_id
        assert joined.parent.span_id == message.context.span_id
        assert joined.context.span_id != message.context.span_id
    # Only a message starts a turn, so only a message moves the stored context.
    assert conversation["turn_trace"] == tracing.trace_parent(message)
    following = await turn([idle], message="Now change the greeting")
    assert following.parent is None
    assert following.context.trace_id != message.context.trace_id
    assert conversation["turn_trace"] == tracing.trace_parent(following)


@pytest.mark.parametrize(
    "parent",
    [None, "", "not-a-trace-context", f"00-{'0' * 32}-{'0' * 16}-01", "00-zz-zz-01"],
)
def test_missing_or_malformed_trace_context_starts_a_new_trace(captured_traces, parent):
    with tracing.builder_trace(
        user=SimpleNamespace(id=3, selected_organization_id=7),
        session_id=uuid4(),
        operation="turn",
        input={},
        parent=parent,
    ):
        pass
    (span,) = captured_traces.get_finished_spans()
    assert span.parent is None
    assert span.attributes["langfuse.trace.name"] == "workflow_builder.turn"


def test_trace_output_is_this_turns_reply_and_states_mode_packs_and_receipts(
    captured_traces,
):
    earlier = [
        {"id": "1", "role": "user", "content": "Build a receptionist"},
        {"id": "2", "role": "assistant", "content": "Your receptionist is ready."},
        {"id": "3", "role": "user", "content": "Add a calculator"},
    ]
    card = {"id": "card", "kind": "approval", "action": "create_tool"}
    with tracing.builder_trace(
        user=SimpleNamespace(id=3, selected_organization_id=7),
        session_id=uuid4(),
        operation="turn",
        input={},
    ) as span:
        tracing.record_turn_event(
            span,
            {
                "type": "session",
                "session": {
                    "messages": earlier,
                    "pending": [card],
                    "checkpoint": "waiting",
                    "mode": "build",
                    "loaded_packs": ["tools_integrations"],
                },
            },
        )
        waiting = dict(span.attributes)
        tracing.record_turn_event(
            span,
            {
                "type": "session",
                "session": {
                    "messages": [
                        *earlier,
                        {"id": "4", "role": "assistant", "content": "Added it."},
                    ],
                    "pending": [],
                    "checkpoint": "done",
                    "mode": "build",
                    "loaded_packs": ["tools_integrations"],
                    "receipts": [{"kind": "tool_created", "name": "Calculator"}],
                },
            },
        )
    # A turn that stops at a card has not replied yet: the earlier reply is
    # not reported as this turn's output.
    stopped = json.loads(waiting["langfuse.observation.output"])
    assert waiting["builder.outcome"] == "waiting_for_approval"
    assert stopped["message"] is None and stopped["approvals"] == [card]
    (root,) = captured_traces.get_finished_spans()
    output = json.loads(root.attributes["langfuse.observation.output"])
    assert output["message"] == "Added it." and output["outcome"] == "completed"
    assert (
        root.attributes["langfuse.trace.output"]
        == (root.attributes["langfuse.observation.output"])
    )
    assert root.attributes["builder.mode"] == "build"
    assert root.attributes["builder.loaded_packs"] == ("tools_integrations",)
    assert json.loads(root.attributes["builder.receipts"]) == [
        {"kind": "tool_created", "name": "Calculator"}
    ]


@pytest.mark.asyncio
async def test_token_usage_and_tool_errors_are_separate_trace_fields(
    captured_traces, monkeypatch
):
    from langchain_core.messages import HumanMessage

    from api.services.workflow.builder import call_builder_tool
    from api.services.workflow.builder_runtime import model as adapter

    def completion(**usage):
        return {"choices": [{"message": {"content": "Hello"}}], "usage": usage}

    monkeypatch.setattr(adapter, "builder_service_key", AsyncMock(return_value="key"))
    monkeypatch.setattr(
        adapter.mps_service_key_client,
        "create_agent_builder_completion",
        AsyncMock(
            side_effect=[
                completion(
                    prompt_tokens=1000,
                    completion_tokens=40,
                    prompt_tokens_details={"cached_tokens": 600},
                ),
                completion(
                    prompt_tokens=1200,
                    completion_tokens=60,
                    cache_read_input_tokens=900,
                    cache_creation_input_tokens=300,
                ),
                {"choices": [{"message": {"content": "No usage reported"}}]},
            ]
        ),
    )
    model = adapter.BuilderChatModel(organization_id=7, user_id="3")
    failing = AsyncMock()
    failing.call_tool.return_value = SimpleNamespace(
        is_error=True,
        content=[
            SimpleNamespace(text="Error calling tool 'get_tool': 404: No such tool")
        ],
    )
    # Outside a builder trace there is nothing to add to, and nothing fails.
    tracing.record_usage({"prompt_tokens": 5})
    tracing.record_tool_error("fixable", "http_404")
    with tracing.builder_trace(
        user=SimpleNamespace(id=3, selected_organization_id=7),
        session_id=uuid4(),
        operation="turn",
        input={},
    ):
        for _ in range(3):
            await model.ainvoke([HumanMessage(content="Hello")])
        for _ in range(2):
            failure = await call_builder_tool(failing, "get_tool", {"tool_uuid": "x"})
            assert failure["error_code"] == "http_404"
    (root,) = captured_traces.get_finished_spans()
    usage = {
        key.removeprefix("builder.usage."): value
        for key, value in root.attributes.items()
        if key.startswith("builder.usage.")
    }
    assert usage == {
        "model_calls": 2,
        "prompt_tokens": 2200,
        "completion_tokens": 100,
        "cached_tokens": 1500,
        "cache_write_tokens": 300,
    }
    assert json.loads(root.attributes["builder.tool_errors"]) == {"fixable:http_404": 2}


def test_a_turn_that_fails_still_reports_what_it_used(captured_traces):
    with pytest.raises(RuntimeError):
        with tracing.builder_trace(
            user=SimpleNamespace(id=3, selected_organization_id=7),
            session_id=uuid4(),
            operation="turn",
            input={},
        ):
            tracing.record_usage({"prompt_tokens": 1000, "completion_tokens": 40})
            tracing.record_tool_error("transient", "tool_failed")
            raise RuntimeError("the worker lost its connection")
    (root,) = captured_traces.get_finished_spans()
    # The model call was paid for whether or not the turn finished.
    assert root.attributes["builder.usage.prompt_tokens"] == 1000
    assert root.attributes["builder.usage.completion_tokens"] == 40
    assert json.loads(root.attributes["builder.tool_errors"]) == {
        "transient:tool_failed": 1
    }


@pytest.mark.asyncio
async def test_call_data_is_read_but_never_copied_into_traces(captured_traces):
    from api.services.workflow.builder import call_builder_tool

    said = "My card number is 4111 1111 1111 1111"

    @mcp_tracing.traced_tool(sensitive=True)
    async def get_call(call_id: int):
        return {"timeline": [{"speaker": "caller", "text": said}]}

    @mcp_tracing.traced_tool
    async def list_tools():
        return {"tools": ["Calculator"]}

    class Relay:
        """Runs the tool the way the in-process MCP client does."""

        raise_on_error = []

        async def call_tool(self, name, arguments, raise_on_error=True):
            self.raise_on_error.append(raise_on_error)
            data = await {"get_call": get_call, "list_tools": list_tools}[name](
                **arguments
            )
            return SimpleNamespace(is_error=False, data=data, content=[])

    with tracing.builder_trace(
        user=SimpleNamespace(id=3, selected_organization_id=7),
        session_id=uuid4(),
        operation="turn",
        input={},
    ):
        # The model still receives what the caller said.
        result = await call_builder_tool(Relay(), "get_call", {"call_id": 12})
        assert result["timeline"][0]["text"] == said
        await call_builder_tool(Relay(), "list_tools", {})
    # The same tool called by an outside MCP client, with no builder turn.
    assert (await get_call(call_id=13))["timeline"][0]["text"] == said
    assert Relay.raise_on_error == [False, False]
    spans = captured_traces.get_finished_spans()
    calls = [span for span in spans if span.name == "mcp.get_call"]
    assert len(calls) == 2
    for call in calls:
        assert json.loads(call.attributes["langfuse.observation.output"]) == {
            "omitted": "call data is not traced"
        }
    assert json.loads(calls[0].attributes["langfuse.observation.input"]) == {
        "call_id": 12
    }
    assert all(said not in str(span.attributes) for span in spans)
    # Other tools are traced in full.
    (listed,) = [span for span in spans if span.name == "mcp.list_tools"]
    assert json.loads(listed.attributes["langfuse.observation.output"]) == {
        "tools": ["Calculator"]
    }


def test_every_tool_the_registry_calls_sensitive_is_traced_that_way():
    from api.mcp_server.tools import call_debugging, call_history
    from api.services.workflow.builder_runtime.registry import PACKS

    names = {tool.name for pack in PACKS for tool in pack.tools if tool.sensitive}
    assert names
    for name in names:
        tool = getattr(call_history, name, None) or getattr(call_debugging, name)
        assert tool.sensitive is True, name
