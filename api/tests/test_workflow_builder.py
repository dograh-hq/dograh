import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastmcp import Client
from httpx import ASGITransport, AsyncClient, ConnectError

from api.errors.failure import ErrorSource, classify_exception
from api.errors.mps import MPS_UNAVAILABLE_PUBLIC_MESSAGE
from api.mcp_server.auth import builder_mcp_operation, builder_mcp_user
from api.mcp_server.server import mcp
from api.mcp_server.ts_bridge import TsBridgeError
from api.schemas.workflow_builder import BuilderSession, BuilderTurnRequest
from api.services.workflow.builder import (
    BUILDER_TOOLS,
    builder_turn,
    call_builder_tool,
    save_builder_draft,
)
from api.services.workflow.builder_runtime.errors import BuilderModelError
from api.services.workflow.builder_runtime.tool_errors import from_tool_failure
from api.services.workflow.builder_runtime.working_copy import source_revision
from api.services.workflow.builder_validation import preview_workflow_code
from api.tests.support.builder_execution import builder_execution  # noqa: F401
from api.tests.support.workflow_authoring import BRIEF
from api.tests.test_workflow_builder_tracing import _captured_traces  # noqa: F401
from api.utils.workflow_revision import workflow_revision

pytestmark = pytest.mark.usefixtures("builder_execution")

VALID_CODE = """import { Workflow } from "@dograh/sdk";
import { startCall, agentNode, endCall } from "@dograh/sdk/typed";
const wf = new Workflow({ name: "Receptionist" });
const start = wf.addTyped(startCall({ name: "Welcome", prompt: "Greet the caller." }));
const qualify = wf.addTyped(agentNode({ name: "Qualify", prompt: "Ask for the caller's name." }));
const end = wf.addTyped(endCall({ name: "Goodbye", prompt: "Say goodbye." }));
wf.edge(start, qualify, { label: "Continue", condition: "The caller is ready" });
wf.edge(qualify, end, { label: "Done", condition: "The name was collected" });"""


async def deployed_specs() -> list[dict]:
    """The MCP tools a turn hands to the builder on this deployment."""
    async with Client(mcp) as client:
        return [
            {"name": item.name}
            for item in await client.list_tools()
            if item.name in BUILDER_TOOLS
        ]


def sse_events(response) -> list[dict]:
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


async def turn_events(pending: list[dict], **request):
    """Run one turn against a checkpoint that is waiting on ``pending``."""
    user = SimpleNamespace(id=1, selected_organization_id=2)
    with patch(
        "api.services.workflow.builder.local_step",
        AsyncMock(return_value={"pending": pending}),
    ) as upstream:
        events = [
            event
            async for event in builder_turn(
                user, uuid4(), BuilderTurnRequest(request_id=uuid4(), **request)
            )
        ]
    return events, upstream


@pytest.mark.asyncio
async def test_preview_uses_real_parser_and_does_not_save():
    with (
        patch(
            "api.services.workflow.builder_validation.validate_workflow_tool_name_collisions",
            AsyncMock(return_value=[]),
        ),
        patch(
            "api.services.workflow.builder_validation.db_client.create_workflow",
            AsyncMock(),
        ) as create,
    ):
        result = await preview_workflow_code(VALID_CODE, 17)
    assert result["valid"], result
    assert len(result["workflow"]["nodes"]) == 3
    assert result["name"] == "Receptionist"
    create.assert_not_called()


@pytest.mark.asyncio
async def test_preview_says_why_the_validator_could_not_run():
    failure = TsBridgeError(
        "ts_validator exited 1: <full stderr>",
        cause="Cannot find package '@dagrejs/dagre'. Run `npm ci`.",
    )
    with patch(
        "api.services.workflow.builder_validation.parse_code",
        AsyncMock(side_effect=failure),
    ):
        result = await preview_workflow_code(VALID_CODE, 17)
    assert result == {
        "valid": False,
        "error": "Workflow validator could not run. Cannot find package"
        " '@dagrejs/dagre'. Run `npm ci`. This is a server problem, not an"
        " error in the workflow code.",
    }


@pytest.mark.asyncio
async def test_preview_rejects_executable_code_and_foreign_references():
    assert not (await preview_workflow_code("process.exit(0);", 17))["valid"]
    code = VALID_CODE.replace(
        'name: "Qualify",', 'name: "Qualify", tool_uuids: ["other-org-tool"],'
    )
    with (
        patch(
            "api.services.workflow.builder_validation.validate_workflow_tool_name_collisions",
            AsyncMock(return_value=[]),
        ),
        patch(
            "api.services.workflow.builder_validation.db_client.get_tools_for_organization",
            AsyncMock(return_value=[]),
        ) as catalog,
    ):
        result = await preview_workflow_code(code, 17)
    assert not result["valid"]
    assert "reference" in result["error"]
    catalog.assert_awaited_once_with(organization_id=17, status="active")


@pytest.mark.asyncio
async def test_mcp_relay_keeps_concurrent_organizations_separate():
    async def catalog(organization_id, **kwargs):
        await asyncio.sleep(0)
        assert builder_mcp_operation.get() == f"op-{organization_id}"
        return [
            SimpleNamespace(
                tool_uuid=f"org-{organization_id}",
                name="Test",
                description="",
                category="api",
            )
        ]

    async def call(org):
        token = builder_mcp_user.set(
            SimpleNamespace(id=org, selected_organization_id=org)
        )
        try:
            async with Client(mcp) as client:
                return await call_builder_tool(
                    client, "list_tools", {}, operation_id=f"op-{org}"
                )
        finally:
            builder_mcp_user.reset(token)

    with patch(
        "api.mcp_server.tools.catalog.db_client.get_tools_for_organization",
        side_effect=catalog,
    ):
        first, second = await asyncio.gather(call(1), call(2))
    # A result is always an object, so a failure can be told from data.
    assert [item["tool_uuid"] for item in first["result"]] == ["org-1"]
    assert [item["tool_uuid"] for item in second["result"]] == ["org-2"]
    assert builder_mcp_user.get() is None
    assert builder_mcp_operation.get() is None


@pytest.mark.asyncio
async def test_relay_returns_typed_failures_instead_of_raising():
    token = builder_mcp_user.set(SimpleNamespace(id=3, selected_organization_id=27))
    try:
        async with Client(mcp) as client:
            unknown = await call_builder_tool(
                client, "get_voice_prompting_guide", {"topic": "unknown"}
            )
            invalid = await call_builder_tool(client, "get_node_type", {"nope": 1})
    finally:
        builder_mcp_user.reset(token)
    # The tool's own message says what to change, so the model can fix the call.
    assert unknown["error_kind"] == "fixable" and unknown["error_code"] == "http_404"
    assert unknown["error"].startswith("Unknown voice-prompting topic: 'unknown'.")
    assert "turn_taking" in unknown["error"]
    assert invalid["error_kind"] == "fixable"
    assert invalid["error_code"] == "invalid_arguments" and "name" in invalid["error"]
    # A crash is retried at most once and its text never reaches the model.
    broken = AsyncMock()
    broken.call_tool.side_effect = RuntimeError(
        "password=hunter2 rejected at /srv/api/db/client.py"
    )
    crash = await call_builder_tool(broken, "list_tools", {})
    assert crash["error_kind"] == "transient" and crash["error_code"] == "tool_failed"
    assert "hunter2" not in json.dumps(crash) and "/srv" not in json.dumps(crash)
    broken.call_tool.assert_awaited_once_with("list_tools", {}, raise_on_error=False)
    assert builder_mcp_operation.get() is None
    # A server error's detail can be a subprocess's stderr. It is not passed on,
    # while a refusal the caller can act on keeps its message.
    server = from_tool_failure(
        "get_workflow_code",
        "Error calling tool 'get_workflow_code': 500: node: /srv/app/bridge.js:12 "
        "TypeError at Object.<anonymous>",
    )
    assert server["error_kind"] == "transient" and server["error_code"] == "http_500"
    assert "bridge.js" not in json.dumps(server) and "/srv" not in json.dumps(server)
    limited = from_tool_failure(
        "list_calls", "Error calling tool 'list_calls': 429: Slow down for a minute."
    )
    assert limited["error_kind"] == "transient"
    assert limited["error"] == "Slow down for a minute."


@pytest.mark.asyncio
async def test_turn_relays_reads_concurrently_and_keeps_results_matched():
    user = SimpleNamespace(id=3, selected_organization_id=27)
    session_id = uuid4()
    pending = [
        {
            "id": topic,
            "kind": "mcp",
            "tool_name": "get_voice_prompting_guide",
            "arguments": {"topic": topic},
        }
        for topic in ("common_guidelines", "turn_taking")
    ]
    started = set()
    both_started = asyncio.Event()
    second_finished = asyncio.Event()

    async def read(client, name, arguments, **kwargs):
        assert builder_mcp_user.get() is user
        topic = arguments["topic"]
        started.add(topic)
        if len(started) == 2:
            both_started.set()
        # A sequential relay would time out here. Complete in reverse order.
        await asyncio.wait_for(both_started.wait(), timeout=2)
        if topic == "common_guidelines":
            await asyncio.wait_for(second_finished.wait(), timeout=2)
        else:
            second_finished.set()
        return {"content": topic}

    with (
        patch(
            "api.services.workflow.builder.local_step",
            AsyncMock(
                side_effect=[
                    {"id": str(session_id), "checkpoint": "reads", "pending": pending},
                    {"id": str(session_id), "checkpoint": "done", "pending": []},
                ]
            ),
        ) as step,
        patch("api.services.workflow.builder.call_builder_tool", side_effect=read),
    ):
        events = [
            event
            async for event in builder_turn(
                user, session_id, BuilderTurnRequest(request_id=uuid4())
            )
        ]
    assert events[-1]["type"] == "done", events
    assert step.await_args_list[1].args[2]["resume"] == {
        item["id"]: {"content": item["arguments"]["topic"]} for item in pending
    }
    assert builder_mcp_user.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, output, told",
    [
        ({"dry_run": False}, {"updated": True}, True),
        # A preview, a save that changed nothing and a refused save leave the
        # agent as the page already has it.
        ({"dry_run": True}, {"valid": True, "changes": []}, False),
        ({"dry_run": False}, {"updated": False}, False),
        ({"dry_run": False}, {"error": "refused", "error_kind": "fixable"}, False),
    ],
)
async def test_a_saved_settings_change_tells_the_page_to_reload(
    arguments, output, told
):
    user = SimpleNamespace(id=3, selected_organization_id=27)
    session_id = uuid4()
    pending = [
        {
            "id": "settings",
            "kind": "mcp",
            "tool_name": "update_agent_settings",
            "arguments": {"workflow_id": 41, "changes": {"a": 1}, **arguments},
        }
    ]
    with (
        patch(
            "api.services.workflow.builder.local_step",
            AsyncMock(
                side_effect=[
                    {"id": str(session_id), "checkpoint": "write", "pending": pending},
                    {"id": str(session_id), "checkpoint": "done", "pending": []},
                ]
            ),
        ),
        patch(
            "api.services.workflow.builder.call_builder_tool",
            AsyncMock(return_value=output),
        ),
    ):
        events = [
            event
            async for event in builder_turn(
                user, session_id, BuilderTurnRequest(request_id=uuid4())
            )
        ]
    assert events[-1]["type"] == "done", events
    assert ({"type": "saved", "workflow_id": 41} in events) is told


@pytest.mark.asyncio
async def test_browser_cannot_supply_mcp_results_or_call_write_tools():
    client = AsyncMock()
    for name in ("create_workflow", "save_workflow", "delete_workflow"):
        refused = await call_builder_tool(client, name, {"code": VALID_CODE})
        # Never retried: the tool is not one the builder may run at all.
        assert refused["error_kind"] == "fatal"
        assert refused["error_code"] == "not_allowed"
    client.call_tool.assert_not_called()
    waiting_on_tool = [{"id": "tool", "kind": "mcp"}]
    events, upstream = await turn_events(
        waiting_on_tool, answers={"tool": {"valid": ["true"]}}
    )
    assert events[-1]["type"] == "error"
    assert events[-1]["status_code"] == 422
    assert "questions" in events[-1]["message"]
    assert upstream.await_count == 1
    # Skipping a card is not a way to resume a tool either.
    events, upstream = await turn_events(waiting_on_tool, skip_questions=True)
    assert events[-1]["type"] == "error"
    assert events[-1]["status_code"] == 422
    assert upstream.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,kind,interrupt_id,message",
    [
        ("approval", "mcp", "pending", "No matching requirements"),
        ("approval", "questions", "pending", "No matching requirements"),
        ("approval", "approval", "pending", "No matching requirements"),
        ("approval", "plan_approval", "old-plan", "No matching requirements"),
        ("tool_approval", "mcp", "pending", "No matching change"),
        ("tool_approval", "questions", "pending", "No matching change"),
        ("tool_approval", "plan_approval", "pending", "No matching change"),
        ("tool_approval", "approval", "old-change", "No matching change"),
    ],
)
async def test_browser_cannot_use_approval_to_resume_other_interrupts(
    field, kind, interrupt_id, message
):
    decision = {"interrupt_id": interrupt_id, "decision": "approve"}
    if field == "approval":
        decision["brief_revision"] = 1
    events, upstream = await turn_events(
        [{"id": "pending", "kind": kind}], **{field: decision}
    )
    assert events[-1]["type"] == "error"
    assert events[-1]["status_code"] == 409
    assert message in events[-1]["message"]
    assert upstream.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["plan_approval", "approval"])
@pytest.mark.parametrize(
    "request_input",
    [{"answers": {"card": {"decision": ["approve"]}}}, {"skip_questions": True}],
    ids=["answers", "skip"],
)
async def test_browser_cannot_answer_a_plan_or_an_approval_as_a_question(
    kind, request_input
):
    events, upstream = await turn_events(
        [{"id": "card", "kind": kind}], **request_input
    )
    assert events[-1]["type"] == "error"
    assert events[-1]["status_code"] == 422
    assert upstream.await_count == 1


@pytest.mark.asyncio
async def test_skipping_resumes_only_the_question_card():
    user = SimpleNamespace(id=1, selected_organization_id=2)
    session_id = uuid4()
    card = {"id": "card", "kind": "questions", "questions": []}
    with patch(
        "api.services.workflow.builder.local_step",
        AsyncMock(
            side_effect=[
                {"id": str(session_id), "checkpoint": "asked", "pending": [card]},
                {"id": str(session_id), "checkpoint": "done", "pending": []},
            ]
        ),
    ) as upstream:
        events = [
            event
            async for event in builder_turn(
                user,
                session_id,
                BuilderTurnRequest(
                    request_id=uuid4(), checkpoint="asked", skip_questions=True
                ),
            )
        ]
    assert events[-1]["type"] == "done", events
    assert upstream.await_args.args[2]["resume"] == {"card": {"skipped": True}}


@pytest.mark.asyncio
async def test_save_revalidates_and_uses_stable_org_scoped_retry_key(
    builder_execution,  # noqa: F811
):
    user = SimpleNamespace(id=3, provider_id="user-3", selected_organization_id=7)
    session_id = uuid4()
    definition = {"nodes": [], "edges": []}
    state = BuilderSession(
        id=session_id,
        checkpoint="current",
        proposal={
            "name": "Receptionist",
            "code": VALID_CODE,
            "summary": "Ready",
            "workflow": definition,
        },
        notes={"purpose": "Front desk for a dental clinic"},
        checklist=[
            {
                "id": "a",
                "text": "Connect the booking API",
                "kind": "tool",
                "href": "/tools",
            }
        ],
    )
    row = await builder_execution.open_conversation(user, session_id)
    with (
        patch(
            "api.services.workflow.builder.load_session", AsyncMock(return_value=state)
        ),
        patch(
            "api.services.workflow.builder.preview_workflow_code",
            AsyncMock(
                return_value={
                    "valid": True,
                    "name": "Receptionist",
                    "workflow": definition,
                }
            ),
        ) as preview,
        patch(
            "api.services.workflow.builder.db_client.create_builder_workflow",
            AsyncMock(
                return_value=SimpleNamespace(id=41, workflow_definition=definition)
            ),
        ) as create,
        patch(
            "api.services.workflow.builder.db_client.get_workflow_origin",
            AsyncMock(return_value=("builder", False)),
        ),
    ):
        with pytest.raises(HTTPException) as stale:
            await save_builder_draft(user, session_id, "old")
        assert stale.value.status_code == 409
        create.assert_not_called()
        assert row["workflow_id"] is None
        assert await save_builder_draft(user, session_id, "current") == 41
        assert await save_builder_draft(user, session_id, "current") == 41
    assert preview.call_args.args == (VALID_CODE, 7)
    assert preview.call_args.kwargs == {"tidy": True}
    assert create.call_args_list[0] == create.call_args_list[1]
    assert create.call_args.kwargs["organization_id"] == 7
    assert create.call_args.kwargs["user_id"] == 3
    # From here the conversation belongs to the agent, with nothing to undo.
    assert row["workflow_id"] == 41
    assert row["end_revision"] == workflow_revision(definition)
    assert row["undo_definition"] is None and row["start_revision"] is None
    # Notes and the checklist are stored with the agent, without display links.
    stored = builder_execution.memory[(7, 41)]
    assert stored["notes"]["purpose"] == "Front desk for a dental clinic"
    assert stored["checklist"] == [
        {
            "id": "a",
            "text": "Connect the booking API",
            "kind": "tool",
            "status": "open",
        }
    ]


@pytest.mark.asyncio
async def test_stream_preserves_mps_error_code_status_and_trace(
    monkeypatch, captured_traces
):
    from api.routes.workflow_builder import router
    from api.services.auth.depends import get_user
    from api.services.workflow import builder

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        id=3, selected_organization_id=27
    )
    failure = classify_exception(
        ConnectError("private upstream details"),
        source=ErrorSource.LLM,
        provider="dograh",
    )
    monkeypatch.setattr(
        builder, "builder_step", AsyncMock(side_effect=BuilderModelError(failure))
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/workflow/builder/{uuid4()}/turn",
            json={"request_id": str(uuid4()), "message": "Build an agent"},
        )
    # Headers are already sent when inference starts; the error belongs in SSE.
    assert response.status_code == 200
    events = sse_events(response)
    assert {key: value for key, value in events[-1].items() if key != "seq"} == {
        "type": "error",
        "message": MPS_UNAVAILABLE_PUBLIC_MESSAGE,
        "status_code": 503,
        "error_code": "dograh-connection",
        "retryable": True,
        "upstream_status_code": None,
    }
    assert "private upstream details" not in response.text
    root = next(
        span
        for span in captured_traces.get_finished_spans()
        if span.name == "workflow_builder.turn"
    )
    assert root.attributes["builder.error_code"] == "dograh-connection"
    assert root.attributes["builder.status_code"] == 503
    assert root.attributes["builder.retryable"] is True


@pytest.mark.asyncio
async def test_streaming_route_relays_real_mcp_under_request_identity():
    from api.routes.workflow_builder import router
    from api.services.auth.depends import get_user

    app = FastAPI()
    app.include_router(router)
    user = SimpleNamespace(id=3, selected_organization_id=27)
    app.dependency_overrides[get_user] = lambda: user
    session_id = uuid4()
    initial = {
        "id": str(session_id),
        "checkpoint": "one",
        "messages": [],
        "pending": [
            {"id": "catalog", "kind": "mcp", "tool_name": "list_tools", "arguments": {}}
        ],
        "proposal": None,
        "can_continue": True,
    }
    final = {
        **initial,
        "checkpoint": "two",
        "pending": [],
        "can_continue": False,
        "messages": [{"id": "a", "role": "assistant", "content": "Ready"}],
    }
    with (
        patch(
            "api.services.workflow.builder.local_step",
            AsyncMock(side_effect=[initial, final]),
        ) as upstream,
        patch(
            "api.mcp_server.tools.catalog.db_client.get_tools_for_organization",
            AsyncMock(return_value=[]),
        ) as catalog,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/workflow/builder/{session_id}/turn",
                json={"request_id": str(uuid4()), "message": "Build an agent"},
            )
    assert response.status_code == 200
    assert sse_events(response)[-1]["type"] == "done"
    catalog.assert_awaited_once_with(organization_id=27, status="active")
    assert upstream.call_args.args[2]["resume"] == {"catalog": {"result": []}}
    assert builder_mcp_user.get() is None


@pytest.mark.asyncio
async def test_in_app_editor_loads_saved_source_and_attaches_an_org_tool_without_a_brief(
    monkeypatch,
    builder_execution,  # noqa: F811
):
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from api.mcp_server.tools._workflow_projection import project_workflow_to_sdk_view
    from api.mcp_server.ts_bridge import parse_code
    from api.routes.workflow_builder import router
    from api.services.auth.depends import get_user
    from api.services.workflow.builder_runtime import service as runtime
    from api.services.workflow.builder_runtime.agent import builder_instructions
    from api.tests.support.builder_harness import ScriptedModel, tool_call

    session_id = uuid4()
    saver = InMemorySaver()
    source = (await parse_code(VALID_CODE))["workflow"]
    workflow = SimpleNamespace(
        id=41,
        name="Receptionist",
        user_id=3,
        workflow_definition=source,
        released_definition=None,
    )
    get_workflow = AsyncMock(return_value=workflow)
    monkeypatch.setattr(runtime.db_client, "get_workflow", get_workflow)
    monkeypatch.setattr(
        runtime.db_client, "get_draft_version", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        runtime.db_client,
        "get_workflow_origin",
        AsyncMock(return_value=("blank", True)),
    )
    catalog = AsyncMock(
        return_value=[
            SimpleNamespace(
                tool_uuid="org-calculator",
                name="Calculator",
                description="Arithmetic",
                category="calculator",
            )
        ]
    )
    monkeypatch.setattr(runtime.db_client, "get_tools_for_organization", catalog)
    monkeypatch.setattr(
        "api.services.workflow.builder_validation.validate_workflow_tool_name_collisions",
        AsyncMock(return_value=[]),
    )

    @asynccontextmanager
    async def checkpoints(thread_id, **kwargs):
        yield saver

    monkeypatch.setattr(runtime.db_client, "builder_checkpointer", checkpoints)
    save = AsyncMock()
    monkeypatch.setattr(runtime.db_client, "save_workflow_draft", save)
    view = await project_workflow_to_sdk_view(workflow)
    edits = [
        {
            "old_text": 'name: "Qualify",',
            "new_text": 'name: "Qualify", tool_uuids: ["org-calculator"],',
        },
        {
            "old_text": "Ask for the caller's name.",
            "new_text": "Ask for the caller's name. Use Calculator when the caller requests arithmetic.",
        },
    ]
    edited = view["code"]
    for edit in edits:
        edited = edited.replace(edit["old_text"], edit["new_text"])
    model = ScriptedModel(
        organization_id=27,
        user_id="3",
        replies=[
            # The assistant reads the request and gives it to the builder.
            tool_call("hand_over", {"to": "builder"}, "hand"),
            # The catalog belongs to a toolkit the builder loads on demand.
            tool_call("load_toolkit", {"name": "tools_integrations"}, "load"),
            tool_call("list_tools", {}, "catalog"),
            tool_call(
                "patch_workflow",
                {"expected_revision": source_revision(view["code"]), "edits": edits},
                "patch",
            ),
            AIMessage(content="Added the existing calculator to Qualify."),
        ],
    )
    monkeypatch.setattr(runtime, "BuilderChatModel", lambda **kwargs: model)
    user = SimpleNamespace(id=3, provider_id="user-3", selected_organization_id=27)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user] = lambda: user
    # Opening the builder on the agent is what creates its conversation.
    row = await builder_execution.open_conversation(user, session_id, workflow_id=41)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/workflow/builder/{session_id}/turn",
            json={
                "request_id": str(uuid4()),
                "workflow_id": 41,
                "message": "Let Qualify use our existing Calculator for arithmetic.",
            },
        )
    assert response.status_code == 200
    events = sse_events(response)
    assert events[-1]["type"] == "done", events
    sessions = [event["session"] for event in events if event["type"] == "session"]
    # An edit never stops at a card: only tool relays pause it.
    assert all(item["kind"] == "mcp" for s in sessions for item in s["pending"])
    final = sessions[-1]
    assert not final["pending"]
    assert final["workflow_id"] == 41 and final["mode"] == "build"
    qualify = next(
        node
        for node in final["proposal"]["workflow"]["nodes"]
        if node["data"]["name"] == "Qualify"
    )
    assert qualify["data"]["tool_uuids"] == ["org-calculator"]
    assert final["proposal"]["code"] == edited
    assert final["loaded_packs"] == ["tools_integrations"]
    assert final["messages"][-1]["content"] == (
        "Added the existing calculator to Qualify."
    )
    assert final["messages"][-1]["receipt"] == (
        "Applied 2 edits. Validated. Not tested on a call."
    )
    assert len(model.seen) == 5
    # The assistant's prompt for the first call, and the builder's for every
    # step after the handover, whatever the conversation is doing.
    specs = await deployed_specs()
    assert model.seen[0][0].content == builder_instructions(specs, "assistant")
    system = builder_instructions(specs, "builder")
    assert all(messages[0].content == system for messages in model.seen[1:])
    assert final["holder"] == "builder"
    # The saved source is the opening context, with no brief and no planning.
    opening = model.seen[0][1].content
    assert opening.startswith("<source revision=")
    assert "<page>" not in opening and "<agent>" not in opening
    assert "<toolkit" not in opening
    assert "Greet the caller." in opening
    assert all("approved_brief" not in str(m.content) for m in model.seen[-1][1:])
    assert "org-calculator" in str(model.seen[-1])
    statuses = [event["message"] for event in events if event["type"] == "status"]
    assert "Starting the builder…" in statuses
    assert "Updating your agent…" in statuses
    assert "Agent checks passed." in statuses
    assert all(
        call.args == (41,) and call.kwargs == {"organization_id": 27}
        for call in get_workflow.await_args_list
    )
    # The catalog, the preview and the save each resolve tools for this organisation.
    assert [call.kwargs for call in catalog.await_args_list] == [
        {"organization_id": 27, "status": "active"},
        {"organization_id": 27, "status": "active"},
        {"organization_id": 27, "status": "active"},
    ]
    # The edit is saved to the agent's draft when the turn ends, with its undo.
    assert {"type": "saved", "workflow_id": 41} in [
        {key: value for key, value in event.items() if key != "seq"} for event in events
    ]
    save.assert_awaited_once()
    assert save.await_args.args == (41,)
    assert save.await_args.kwargs["expected_workflow_revision"] == workflow_revision(
        source
    )
    assert row["undo_definition"] == source
    assert row["start_revision"] == workflow_revision(source)
    assert row["title"] == "Let Qualify use our existing Calculator for arithmetic."
    assert final["conversation"]["changes_summary"] == "2 edits"


@pytest.mark.asyncio
async def test_local_builder_routes_inference_and_builds_a_real_preview(
    monkeypatch,
    captured_traces,
    builder_execution,  # noqa: F811
):
    """Exercise HTTP -> local agent -> MCP -> preview -> draft with fake inference."""
    import httpx
    from langgraph.checkpoint.memory import InMemorySaver

    from api.routes.workflow_builder import router
    from api.schemas.ai_model_configuration import EffectiveAIModelConfiguration
    from api.services import mps_service_key_client as mps_client_module
    from api.services.auth.depends import get_user
    from api.services.configuration import model_connections
    from api.services.configuration.registry import DograhLLMService
    from api.services.voice_prompting_guide import render_guide
    from api.services.workflow.builder_runtime import service as runtime
    from api.services.workflow.builder_runtime.agent import builder_instructions
    from api.tests.test_workflow_builder_specialists import BUILD

    saver = InMemorySaver()

    @asynccontextmanager
    async def checkpoints(thread_id, **kwargs):
        yield saver

    monkeypatch.setattr(runtime.db_client, "builder_checkpointer", checkpoints)
    config = AsyncMock(
        return_value=SimpleNamespace(
            effective=EffectiveAIModelConfiguration(
                llm=DograhLLMService(api_key="org-service-key")
            ),
        )
    )
    monkeypatch.setattr(
        model_connections,
        "get_default_model_configuration",
        AsyncMock(return_value=SimpleNamespace(uuid="default-configuration")),
    )
    monkeypatch.setattr(model_connections, "resolve_model_configuration", config)
    monkeypatch.setattr(
        "api.services.workflow.builder_validation.validate_workflow_tool_name_collisions",
        AsyncMock(return_value=[]),
    )
    created = {"nodes": [], "edges": []}
    create = AsyncMock(return_value=SimpleNamespace(id=92, workflow_definition=created))
    monkeypatch.setattr(
        "api.services.workflow.builder.db_client.create_builder_workflow", create
    )
    monkeypatch.setattr(
        "api.services.workflow.builder.db_client.get_workflow_origin",
        AsyncMock(return_value=("builder", False)),
    )
    question = {
        "id": "direction",
        "title": "Inbound or outbound?",
        "kind": "single",
        "options": ["Inbound", "Outbound"],
    }
    replies = [
        ("ask_questions", {"questions": [question]}),
        ("submit_brief", {"brief": BRIEF}),
        ("write_workflow", {"code": VALID_CODE, "expected_revision": ""}),
        (None, "An inbound receptionist"),
    ]
    expected_calls = len(replies)
    # The first message taps the choice to build, so the builder has the
    # conversation from the first call.
    system = builder_instructions(await deployed_specs(), "builder")
    calls = []
    trace_headers = []

    def complete(request):
        assert request.headers["Authorization"] == "Bearer org-service-key"
        assert request.url.path == "/api/v1/agent-builder/chat/completions"
        assert "X-Dograh-Usage-Context" not in request.headers
        body = json.loads(request.content)
        assert body["metadata"]["usage_context"] == "workflow_builder"
        assert "correlation_id" not in body["metadata"]
        assert "mps_billing_version" not in body["metadata"]
        assert "org-service-key" not in str(body)
        # One system prompt and one tool list from planning to building. The
        # prompt is marked so the provider can cache it for the calls that follow.
        assert [
            message["content"]
            for message in body["messages"]
            if message["role"] == "system"
        ] == [
            [
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        ]
        # The builder's own tools, with no toolkit loaded.
        assert {tool["function"]["name"] for tool in body["tools"]} == BUILD
        trace_headers.append(request.headers["traceparent"])
        assert (
            body["metadata"]["builder_session_id"]
            == f"workflow-builder:27:3:{session_id}"
        )
        assert body["metadata"]["builder_turn_id"]
        calls.append(body)
        name, arguments = replies.pop(0)
        message = {"role": "assistant", "content": arguments if name is None else None}
        if name:
            message["tool_calls"] = [
                {
                    "id": f"call-{len(calls)}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ]
        return httpx.Response(200, json={"choices": [{"message": message}]})

    app = FastAPI()
    app.include_router(router)
    user = SimpleNamespace(id=3, provider_id="user-3", selected_organization_id=27)
    app.dependency_overrides[get_user] = lambda: user
    # Keep the test browser's ASGI transport separate from outbound model calls.
    browser = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    actual_client = httpx.AsyncClient
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: actual_client(
            transport=httpx.MockTransport(complete), **kwargs
        ),
    )
    session_id = uuid4()

    async def turn(payload):
        response = await browser.post(
            f"/workflow/builder/{session_id}/turn",
            json={"request_id": str(uuid4()), **payload},
        )
        assert response.status_code == 200
        events = sse_events(response)
        assert events[-1]["type"] == "done", events
        return [event["session"] for event in events if event["type"] == "session"][-1]

    async with browser:
        # Nothing exists for this session until its first message.
        assert (await browser.get(f"/workflow/builder/{session_id}")).status_code == 404
        first = await turn({"message": "Build a receptionist", "capability": "builder"})
        assert first["pending"][0]["kind"] == "questions"
        assert first["conversation"]["title"] == "Build a receptionist"
        plan = await turn(
            {
                "checkpoint": first["checkpoint"],
                "answers": {first["pending"][0]["id"]: {"direction": ["Inbound"]}},
            }
        )
        assert plan["pending"][0]["kind"] == "plan_approval"
        assert plan["proposal"] is None and plan["mode"] == "plan"
        assert len(calls) == 2  # Only discovery and the brief; nothing is built yet.
        restored_plan = await browser.get(f"/workflow/builder/{session_id}")
        assert restored_plan.json()["pending"] == plan["pending"]
        pending = plan["pending"][0]
        final = await turn(
            {
                "checkpoint": plan["checkpoint"],
                "approval": {
                    "interrupt_id": pending["id"],
                    "brief_revision": pending["brief_revision"],
                    "decision": "approve",
                },
            }
        )
        assert not final["can_continue"] and final["mode"] == "build"
        assert len(final["proposal"]["workflow"]["nodes"]) == 3
        assert final["messages"][-1]["receipt"] == (
            "Wrote the agent. Validated. Not tested on a call."
        )
        restored = await browser.get(f"/workflow/builder/{session_id}")
        assert restored.json()["proposal"] == final["proposal"]
        assert "org-service-key" not in restored.text
        assert "org-service-key" not in str(
            await saver.aget_tuple(
                {"configurable": {"thread_id": f"workflow-builder:27:3:{session_id}"}}
            )
        )
        saved = await browser.post(
            f"/workflow/builder/{session_id}/save",
            json={"checkpoint": final["checkpoint"]},
        )
        assert saved.json() == {"workflow_id": 92}
        user.selected_organization_id = 28
        assert (await browser.get(f"/workflow/builder/{session_id}")).status_code == 404
    assert create.call_args.kwargs["organization_id"] == 27
    assert create.call_args.kwargs["builder_session_id"] == str(session_id)
    assert len(calls) == expected_calls
    assert all(args.args[0] == 27 for args in config.await_args_list)
    # The mode is a label on the request. The builder plans until the brief
    # is approved; from then on the conversation is building.
    assert [call["metadata"]["builder_stage"] for call in calls] == [
        "plan",
        "plan",
        "build",
        "build",
    ]
    # The voice guide arrives once with the approved brief, not in every prompt.
    guide = render_guide()
    assert guide not in system
    assert [
        json.dumps(call["messages"]).count(json.dumps(guide)[1:-1]) for call in calls
    ] == [
        0,
        0,
        1,
        1,
    ]
    assert not replies
    # Saving links the conversation and the agent's notes to the new agent.
    row = builder_execution.conversations[str(session_id)]
    assert row["workflow_id"] == 92
    assert row["end_revision"] == workflow_revision(created)
    assert [item["content"] for item in row["transcript"] if item["content"]][0] == (
        "Build a receptionist"
    )
    assert builder_execution.memory[(27, 92)]["notes"]["purpose"].startswith(
        BRIEF["goal"]
    )
    assert builder_mcp_user.get() is None
    from api.services.workflow.builder_runtime.tracing import current_builder_trace

    assert current_builder_trace.get() is None
    spans = captured_traces.get_finished_spans()
    roots = [s for s in spans if s.name.startswith("workflow_builder.")]
    assert [s.attributes["builder.outcome"] for s in roots] == [
        "waiting_for_answers",
        "waiting_for_approval",
        "proposed",
        "saved",
    ]
    assert len({s.attributes["session.id"] for s in roots}) == 1
    message, answer, approval, save = roots
    # One user turn is one trace: the answer and the approval join the trace
    # their message opened, and saving is its own.
    assert message.parent is None and save.parent is None
    for joined in (answer, approval):
        assert joined.context.trace_id == message.context.trace_id
        assert joined.parent.span_id == message.context.span_id
    assert save.context.trace_id != message.context.trace_id
    turn_trace = format(message.context.trace_id, "032x")
    assert row["turn_trace"] == (
        f"00-{turn_trace}-{format(message.context.span_id, '016x')}-01"
    )
    # Inference and tools run under the request that made them.
    assert [header.split("-")[1:3] for header in trace_headers] == [
        [turn_trace, format(span.context.span_id, "016x")]
        for span in (message, answer, approval, approval)
    ]
    children = [s for s in spans if s.name.startswith("mcp.")]
    assert children
    for child in children:
        assert child.context.trace_id == message.context.trace_id
        assert child.parent.span_id == approval.context.span_id
        assert child.attributes["session.id"] == message.attributes["session.id"]
        assert child.attributes["mcp.org_id"] == "27"
    assert json.loads(roots[-1].attributes["langfuse.observation.output"]) == {
        "workflow_id": 92
    }


@pytest.mark.asyncio
async def test_builder_refuses_a_turn_before_storing_it_without_a_dograh_key(
    monkeypatch,
    builder_execution,  # noqa: F811
):
    from api.routes.workflow_builder import router
    from api.services.auth.depends import get_user
    from api.services.workflow.builder_runtime import execution
    from api.services.workflow.builder_runtime import model as adapter

    admitted = AsyncMock()
    # The shared execution fixture stubs the key check; exercise the real one.
    monkeypatch.setattr(execution, "builder_service_key", adapter.builder_service_key)
    monkeypatch.setattr(
        adapter.mps_service_key_client,
        "find_runtime_service_key",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(execution.db_client, "admit_builder_run", admitted)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        id=3, selected_organization_id=27
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as browser:
        response = await browser.post(
            f"/workflow/builder/{uuid4()}/turn",
            json={"request_id": str(uuid4()), "message": "Build a receptionist"},
        )
    assert response.status_code == 400
    assert "Agent builder runs on Dograh models" in response.json()["detail"]
    admitted.assert_not_awaited()
    # Not even an empty conversation is left behind.
    assert not builder_execution.conversations
