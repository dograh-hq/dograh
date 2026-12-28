import asyncio
import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, call, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from api.errors.mps import MPS_UNAVAILABLE_PUBLIC_MESSAGE
from api.schemas.ai_model_configuration import EffectiveAIModelConfiguration
from api.services import mps_service_key_client as mps_client_module
from api.services.configuration.ai_model_configuration import (
    ResolvedAIModelConfiguration,
)
from api.services.configuration.registry import DograhLLMService, OpenAILLMService
from api.services.workflow.builder_runtime.agent import (
    build_agent,
    builder_instructions,
)
from api.services.workflow.builder_runtime.context import INLINE_RESULT_CHARACTERS
from api.services.workflow.builder_runtime.model import BuilderChatModel
from api.services.workflow.builder_runtime.registry import HARNESS_VERSION
from api.services.workflow.builder_runtime.schemas import BuilderStep, validate_answers
from api.services.workflow.builder_runtime.service import run_step
from api.tests.support.builder_harness import (
    PREVIEW_OK,
    Conversation,
    ScriptedModel,
    brief_call,
    spec,
    tool_call,
)
from api.tests.test_workflow_builder import VALID_CODE


def results(conversation, index=-1):
    return [json.loads(m.content) for m in conversation.model.tool_results(index)]


@pytest.mark.asyncio
async def test_unavailable_tools_are_rejected_even_if_the_model_calls_them():
    forbidden = {
        "ls": {"path": "/"},
        "glob": {"pattern": "*"},
        "grep": {"pattern": "instructions"},
        "read_file": {"file_path": "/instructions.md"},
        "write_file": {"file_path": "/test.md", "content": "test"},
        "edit_file": {"file_path": "/test.md", "old_string": "a", "new_string": "b"},
        "delete": {"file_path": "/test.md"},
        "execute": {"command": "pwd"},
        "task": {"description": "Read files", "subagent_type": "general-purpose"},
        "write_todos": {"todos": []},
        "list_docs": {},
        "read_artifact": {"id": "example"},
        "create_workflow": {"code": VALID_CODE},
        "save_workflow": {"workflow_id": 41, "code": VALID_CODE},
    }
    # Even an expanded MCP catalog cannot introduce these tools into the graph.
    conversation = Conversation(
        [
            *[tool_call(name, args, name) for name, args in forbidden.items()],
            AIMessage(content="Please provide the business information to include."),
        ],
        specs=[spec(name) for name in ["list_node_types", *forbidden]],
    )
    result = await conversation.step(message="Build an agent")
    # Nothing was relayed to the platform and nothing is left to run.
    assert not result["pending"]
    assert not result["can_continue"]
    for index in range(len(conversation.model.seen)):
        assert forbidden.keys().isdisjoint(conversation.model.tool_names(index))
    assert "list_node_types" in conversation.model.tool_names()
    responses = {m.tool_call_id: m for m in conversation.model.tool_results()}
    assert set(responses) == set(forbidden)
    for name, message in responses.items():
        refusal = json.loads(message.content)
        assert message.status == "error"
        assert refusal["error_code"] == "unknown_tool"
        assert refusal["error_kind"] == "fixable"
        # The refusal says what can be used instead.
        assert name not in refusal["loaded_tools"]
        assert "hand_over" in refusal["error"]
    assert (await conversation.state()).get("working_code") is None


@pytest.mark.asyncio
async def test_large_tool_results_remain_readable_without_file_tools():
    conversation = Conversation(
        [
            brief_call(),
            tool_call("get_voice_prompting_guide", {}, "guide"),
            AIMessage(content="What greeting should we use?"),
        ]
    )
    await conversation.step(message="Build an agent")
    await conversation.approve()
    assert conversation.pending_tool() == "get_voice_prompting_guide"
    # Exceeds what is shown to the model inline.
    content = "".join(f"Guidance {index}. " for index in range(7000))
    await conversation.relay({"content": content})
    preview = results(conversation)[-1]
    shown = conversation.model.tool_results()[-1].content
    assert preview["truncated"]
    assert len(shown) < INLINE_RESULT_CHARACTERS + 1000
    stored = (await conversation.state())["tool_results"][preview["result_id"]]
    full = stored["content"]
    assert json.loads(full)["content"] == content
    assert preview["preview"] == full[:INLINE_RESULT_CHARACTERS]
    # The rest is read page by page from the stored result, not from a file.
    conversation.model.replies.extend(
        [
            tool_call(
                "read_tool_result",
                {
                    "result_id": preview["result_id"],
                    "offset": preview["next_offset"],
                    "limit": 2000,
                },
                "page",
            ),
            tool_call("read_tool_result", {"result_id": "unknown"}, "missing"),
            AIMessage(content="Read the rest."),
        ]
    )
    await conversation.step(message="Read the rest of the guide")
    page, missing = results(conversation)[-2:]
    start = preview["next_offset"]
    assert page["content"] == full[start : start + 2000]
    assert page["next_offset"] == start + 2000 and page["characters"] == len(full)
    assert missing["error_code"] == "unknown_result"


@pytest.mark.asyncio
async def test_questions_mcp_proposal_and_replay_survive_rebuilding_agent():
    question = {
        "id": "direction",
        "title": "Inbound or outbound?",
        "kind": "single",
        "options": ["Inbound", "Outbound"],
        "allow_custom": False,
    }
    conversation = Conversation(
        [
            tool_call("ask_questions", {"questions": [question]}, "question"),
            brief_call(),
            tool_call("get_voice_prompting_guide", {}, "guide"),
            tool_call(
                "write_workflow",
                {"code": "workflow source", "expected_revision": ""},
                "draft",
            ),
            AIMessage(content="An inbound receptionist"),
        ]
    )
    model, saver, specs = conversation.model, conversation.saver, conversation.specs
    config, session_id = conversation.config, conversation.session
    graph = build_agent(model, saver, specs)
    first_request = BuilderStep(
        request_id=uuid4(),
        message="Build a receptionist",
        capability="builder",
        tools=specs,
    )
    first = await run_step(graph, config, session_id, first_request)
    assert first["pending"][0]["kind"] == "questions"
    assert len(model.replies) == 4
    # Idempotent replay does not invoke the model again.
    assert await run_step(graph, config, session_id, first_request) == first
    assert len(model.replies) == 4
    # A fresh graph represents a different worker restoring persisted state.
    graph = build_agent(model, saver, specs)
    assert (await run_step(graph, config, session_id, None))["pending"] == first[
        "pending"
    ]
    conversation.current = first
    with pytest.raises(HTTPException) as invalid:
        await conversation.resume({"direction": ["Invalid"]})
    assert invalid.value.status_code == 422
    second = await conversation.resume({"direction": ["Inbound"]})
    assert second["pending"][0]["kind"] == "plan_approval"
    await conversation.approve()
    assert conversation.pending_tool() == "get_voice_prompting_guide"
    await conversation.relay({"topics": []})
    assert conversation.pending_tool() == "preview_workflow"
    final = await conversation.validate("workflow source")
    assert final["proposal"]["name"] == "Receptionist"
    assert final["proposal"]["code"] == "workflow source"
    assert not final["can_continue"]
    assert final["messages"][-1]["content"] == final["proposal"]["summary"]
    assert not model.replies
    # Every model call, planning or building, starts from the builder's
    # instructions.
    assert all(
        messages[0].type == "system"
        and messages[0].content == builder_instructions(specs, "builder")
        for messages in model.seen
    )


@pytest.mark.asyncio
async def test_stale_checkpoint_and_other_owner_do_not_modify_thread():
    conversation = Conversation(
        [AIMessage(content="Hello"), AIMessage(content="Never sent")], specs=[]
    )
    conversation.config = {
        "configurable": {"thread_id": f"12:3:{conversation.session}"}
    }
    first = await conversation.step(message="Hi")
    graph, session_id = conversation.graph, conversation.session
    for checkpoint in (None, "an-older-checkpoint"):
        with pytest.raises(HTTPException) as stale:
            await run_step(
                graph,
                conversation.config,
                session_id,
                BuilderStep(
                    request_id=uuid4(), message="Overwrite", checkpoint=checkpoint
                ),
            )
        assert stale.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        await run_step(
            graph,
            {"configurable": {"thread_id": f"13:3:{session_id}"}},
            session_id,
            None,
        )
    assert missing.value.status_code == 404
    # The thread is exactly as the first request left it.
    assert await run_step(graph, conversation.config, session_id, None) == first
    assert len(conversation.model.seen) == 1


@pytest.mark.asyncio
async def test_a_checkpoint_from_another_harness_version_is_read_only():
    conversation = Conversation(
        [AIMessage(content="Hello"), AIMessage(content="Never sent")], specs=[]
    )
    await conversation.step(message="Hi")
    # A conversation started before a deploy that changed tools or state.
    await conversation.graph.aupdate_state(
        conversation.config, {"harness_version": HARNESS_VERSION - 1}
    )
    older = await run_step(
        conversation.graph, conversation.config, conversation.session, None
    )
    assert older["harness_version"] == HARNESS_VERSION - 1
    # It can still be read, but nothing resumes or extends it.
    assert [m["content"] for m in older["messages"]] == ["Hi", "Hello"]
    conversation.current = older
    with pytest.raises(HTTPException) as refused:
        await conversation.step(message="Carry on")
    assert refused.value.status_code == 409
    assert "Start a new conversation" in refused.value.detail
    assert len(conversation.model.seen) == 1


def test_multiselect_and_custom_answers():
    questions = [
        {
            "id": "fields",
            "title": "Collect what?",
            "kind": "multiple",
            "options": ["Name", "Email"],
        }
    ]
    answers = {"fields": ["Name", "Email", "Preferred time"]}
    assert validate_answers(questions, answers) == answers
    with pytest.raises(ValueError):
        validate_answers(questions, {"fields": []})
    # The whole card can be skipped, but not answered in part.
    assert validate_answers(questions, {"skipped": True}) == {"skipped": True}
    with pytest.raises(ValueError):
        validate_answers(questions, {"fields": ["Name"], "skipped": True})


@pytest.fixture
def managed_builder_config(monkeypatch):
    from api.services.configuration import model_connections
    from api.services.workflow.builder_runtime import model as adapter

    config = AsyncMock(
        return_value=SimpleNamespace(
            effective=EffectiveAIModelConfiguration(
                llm=DograhLLMService(api_key="org-service-key")
            ),
        )
    )
    minted = AsyncMock(return_value={"correlation_id": "builder-correlation"})
    monkeypatch.setattr(
        model_connections,
        "get_default_model_configuration",
        AsyncMock(return_value=SimpleNamespace(uuid="default-configuration")),
    )
    monkeypatch.setattr(model_connections, "resolve_model_configuration", config)
    monkeypatch.setattr(adapter.mps_service_key_client, "create_correlation_id", minted)
    return config, minted


@pytest.mark.asyncio
async def test_model_adapter_preserves_reasoning_and_provider_tool_metadata(
    managed_builder_config,
):
    raw_call = {
        "id": "call-1",
        "type": "function",
        "function": {"name": "list_node_types", "arguments": "{}"},
        "provider_specific_fields": {"thought_signature": "provider-signature"},
    }
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "Provider reasoning",
                    "tool_calls": [raw_call],
                }
            }
        ]
    }
    model = BuilderChatModel(organization_id=2, user_id="3")
    from api.services.workflow.builder_runtime import model as adapter

    complete = AsyncMock(
        side_effect=[
            response,
            {"choices": [{"message": {"content": "Ready"}}]},
        ]
    )
    with patch.object(
        adapter.mps_service_key_client, "create_agent_builder_completion", complete
    ):
        first = await model.ainvoke([HumanMessage(content="Build an agent")])
        await model.ainvoke(
            [
                HumanMessage(content="Build an agent"),
                first,
                ToolMessage(content="[]", tool_call_id="call-1"),
            ]
        )
    assert complete.await_count == 2
    payload = complete.await_args.kwargs
    assert payload["service_key"] == "org-service-key"
    assert "model" not in payload
    assert payload["metadata"]["usage_context"] == "workflow_builder"
    assert payload["metadata"]["dograh_organization_id"] == "2"
    assert "correlation_id" not in payload["metadata"]
    assert "mps_billing_version" not in payload["metadata"]
    config, minted = managed_builder_config
    assert config.await_args_list == [call(2, default_row=ANY)] * 2
    minted.assert_not_awaited()
    assert "org-service-key" not in model.model_dump_json()
    assert "org-service-key" not in str(payload["messages"])
    wire = payload["messages"]
    assert wire[1]["reasoning_content"] == "Provider reasoning"
    assert wire[1]["tool_calls"] == [raw_call]


@pytest.mark.asyncio
async def test_scenario_uses_current_tools_when_replaying_provider_history(
    managed_builder_config, monkeypatch
):
    from api.services.workflow.builder_runtime import model as adapter

    monkeypatch.setattr(adapter, "BUILDER_PROMPT_CACHE_ENABLED", False)
    completion = AsyncMock(return_value={"choices": [{"message": {"content": "OK"}}]})
    monkeypatch.setattr(adapter, "_completion_with_retry", completion)
    model = BuilderChatModel(organization_id=2, user_id="3")
    previous = tool_call("hold_slot", {"time": "16:30"}, "old")
    previous.additional_kwargs["mps_message"] = {
        "tool_calls": [
            {
                "id": "old",
                "type": "function",
                "function": {"name": "hold_slot", "arguments": '{"time":"16:30"}'},
            }
        ]
    }
    await model.bind_tools([]).ainvoke(
        [
            HumanMessage(content="Book it"),
            previous,
            ToolMessage(content='{"status":"done"}', tool_call_id="old"),
        ],
        authoring_stage="scenario",
    )
    payload = completion.await_args.kwargs
    assert [m["role"] for m in payload["messages"]] == ["user", "user"]
    record = payload["messages"][1]["content"]
    assert "16:30" in record and "done" in record
    assert "hold_slot" not in record
    assert previous.tool_calls[0]["name"] == "hold_slot"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "llm",
    [
        None,
        DograhLLMService(api_key=""),
        DograhLLMService(api_key="   "),
        OpenAILLMService(api_key="byok-secret"),
    ],
    ids=["missing", "empty", "blank", "byok"],
)
@pytest.mark.parametrize("deployment", ["oss", "saas"])
async def test_model_adapter_requires_a_dograh_key(
    monkeypatch, managed_builder_config, llm, deployment
):
    from api.services.configuration import ai_model_configuration
    from api.services.workflow.builder_runtime import model as adapter

    monkeypatch.setattr(adapter, "DEPLOYMENT_MODE", deployment)
    monkeypatch.setattr(
        ai_model_configuration,
        "get_resolved_ai_model_configuration",
        AsyncMock(
            return_value=ResolvedAIModelConfiguration(
                effective=EffectiveAIModelConfiguration(llm=llm),
                source="organization_v3",
            )
        ),
    )
    monkeypatch.setattr(
        mps_client_module.db_client,
        "list_provider_connections",
        AsyncMock(return_value=[]),
    )
    # A leftover process-wide key cannot enable an unconfigured organization.
    monkeypatch.setenv("WORKFLOW_BUILDER_MPS_API_KEY", "unrelated-server-key")
    model = BuilderChatModel(organization_id=2, user_id="3")
    with (
        patch.object(mps_client_module.httpx, "AsyncClient") as client,
        pytest.raises(HTTPException) as error,
    ):
        await model.ainvoke([HumanMessage(content="Hello")])
    assert error.value.status_code == 400
    assert "Agent builder runs on Dograh models" in error.value.detail
    assert ("account in Billing" in error.value.detail) == (deployment == "oss")
    assert ("Providers page" in error.value.detail) == (deployment == "saas")
    managed_builder_config[1].assert_not_awaited()
    client.assert_not_called()


@pytest.mark.asyncio
async def test_model_adapter_uses_a_dograh_connection_beside_a_byok_default(
    monkeypatch,
):
    """Connecting a Dograh account never replaces a BYOK default, yet enables the builder."""
    from api.services.configuration import ai_model_configuration
    from api.services.workflow.builder_runtime import model as adapter

    monkeypatch.setattr(
        ai_model_configuration,
        "get_resolved_ai_model_configuration",
        AsyncMock(
            return_value=ResolvedAIModelConfiguration(
                effective=EffectiveAIModelConfiguration(
                    llm=OpenAILLMService(api_key="byok-secret")
                ),
                source="organization_v3",
            )
        ),
    )
    monkeypatch.setattr(
        mps_client_module.db_client,
        "list_provider_connections",
        AsyncMock(
            return_value=[
                SimpleNamespace(provider="openai", credentials={"api_key": "byok"}),
                SimpleNamespace(
                    provider="dograh", credentials={"api_key": "connected-key"}
                ),
            ]
        ),
    )
    completion = AsyncMock(
        return_value={
            "choices": [
                {
                    "message": {"role": "assistant", "content": "Hi"},
                    "finish_reason": "stop",
                }
            ]
        }
    )
    monkeypatch.setattr(
        adapter.mps_service_key_client, "create_agent_builder_completion", completion
    )
    await BuilderChatModel(organization_id=2, user_id="3").ainvoke(
        [HumanMessage(content="Hello")]
    )
    assert completion.await_args.kwargs["service_key"] == "connected-key"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "upstream_status,status,error_code,message",
    [
        (400, 400, "dograh-400", "rejected"),
        (401, 401, "dograh-401", "Dograh key"),
        (403, 403, "dograh-403", "Dograh key"),
        (402, 402, "dograh-insufficient-credits", "credits"),
        (429, 429, "dograh-429", "rate limiting"),
        (500, 503, "dograh-500", MPS_UNAVAILABLE_PUBLIC_MESSAGE),
        (503, 503, "dograh-503", MPS_UNAVAILABLE_PUBLIC_MESSAGE),
        (504, 504, "dograh-504", MPS_UNAVAILABLE_PUBLIC_MESSAGE),
    ],
)
async def test_model_adapter_sanitizes_upstream_errors(
    managed_builder_config, monkeypatch, upstream_status, status, error_code, message
):
    from api.services.workflow.builder_runtime import model as adapter

    log = Mock()
    monkeypatch.setattr(adapter, "log_failure", log)
    model = BuilderChatModel(organization_id=2, user_id="3")
    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            upstream_status, json={"detail": "sensitive provider error"}
        )
    )
    with (
        patch.object(
            mps_client_module.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: client_type(transport=transport),
        ),
        pytest.raises(HTTPException) as error,
    ):
        await model.ainvoke([HumanMessage(content="Hello")])
    assert error.value.status_code == status
    assert error.value.error_code == error_code
    assert error.value.upstream_status_code == upstream_status
    assert message in error.value.detail
    assert "sensitive" not in json.dumps(error.value.event())
    log.assert_called_once()
    assert log.call_args.args[0].code == error_code
    assert log.call_args.kwargs["organization_id"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("deployment", ["saas", "oss"])
async def test_builder_reports_mps_credit_denial_as_billing_error(
    managed_builder_config, monkeypatch, deployment
):
    from api.errors.failure import ErrorType
    from api.services.workflow.builder_runtime import errors
    from api.services.workflow.builder_runtime import model as adapter

    monkeypatch.setattr(errors, "DEPLOYMENT_MODE", deployment)
    log = Mock()
    monkeypatch.setattr(adapter, "log_failure", log)
    denial = {
        "detail": {
            "error": "insufficient_credits",
            "message": "private provider message",
            "account_id": "private-account",
            "remaining_credits": 0,
        }
    }
    completion = Mock(return_value=httpx.Response(403, json=denial))
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx.MockTransport(completion), **kwargs
        ),
    )
    with pytest.raises(errors.BuilderModelError) as error:
        await BuilderChatModel(organization_id=2, user_id="3").ainvoke(
            [HumanMessage(content="Hello")]
        )
    completion.assert_called_once()
    account, action = (
        ("This workspace", "Add credits on the Billing page to continue.")
        if deployment == "saas"
        else (
            "The Dograh account of the key your models use",
            "Add credits to that account to continue.",
        )
    )
    assert error.value.event() == {
        "type": "error",
        "message": (
            f"{account} needs more credits to use the workflow builder. {action}"
        ),
        "status_code": 402,
        "upstream_status_code": 403,
        "error_code": "dograh-insufficient-credits",
        "retryable": False,
    }
    failure = log.call_args.args[0]
    assert failure.type == ErrorType.QUOTA_ERROR
    assert failure.code == error.value.error_code
    assert "private" not in failure.internal_message


@pytest.mark.parametrize(
    "body",
    [
        b"not JSON",
        b'{"detail":"insufficient_credits"}',
        b'{"detail":{"error":"access_denied","message":"insufficient_credits"}}',
    ],
)
def test_builder_requires_structured_credit_denial(body):
    from api.services.workflow.builder_runtime.errors import classify_builder_failure

    response = httpx.Response(
        403, content=body, request=httpx.Request("POST", "https://mps.test")
    )
    with pytest.raises(httpx.HTTPStatusError) as error:
        response.raise_for_status()
    assert classify_builder_failure(error.value).code == "dograh-403"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception,status,error_code,message",
    [
        (httpx.ConnectError, 503, "dograh-connection", MPS_UNAVAILABLE_PUBLIC_MESSAGE),
        (httpx.ReadTimeout, 504, "dograh-timeout", MPS_UNAVAILABLE_PUBLIC_MESSAGE),
    ],
)
async def test_model_adapter_reports_transport_errors(
    managed_builder_config, monkeypatch, exception, status, error_code, message
):
    from api.services.workflow.builder_runtime import model as adapter

    monkeypatch.setattr(
        adapter.mps_service_key_client,
        "create_agent_builder_completion",
        AsyncMock(side_effect=exception("private provider details")),
    )
    with pytest.raises(HTTPException) as error:
        await BuilderChatModel(organization_id=2, user_id="3").ainvoke(
            [HumanMessage(content="Hello")]
        )
    assert error.value.status_code == status
    assert error.value.error_code == error_code
    assert error.value.upstream_status_code is None
    assert error.value.retryable is True
    assert message in error.value.detail
    assert "private provider details" not in json.dumps(error.value.event())


@pytest.mark.asyncio
async def test_model_adapter_isolates_org_keys_and_refreshes_configuration(
    monkeypatch, managed_builder_config
):
    config, minted = managed_builder_config
    keys = {2: "org-two-key", 4: "org-four-key"}

    async def lookup(org_id, *, default_row):
        await asyncio.sleep(0)
        assert default_row.uuid == "default-configuration"
        return SimpleNamespace(
            effective=EffectiveAIModelConfiguration(
                llm=DograhLLMService(api_key=keys[org_id])
            ),
        )

    config.side_effect = lookup
    requests = []

    def complete(request):
        import json

        payload = json.loads(request.content)
        org_id = int(payload["metadata"]["dograh_organization_id"])
        assert request.headers["Authorization"] == f"Bearer {keys[org_id]}"
        assert request.url.path == "/api/v1/agent-builder/chat/completions"
        assert "correlation_id" not in payload["metadata"]
        requests.append(org_id)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Hello"}}]}
        )

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(
        mps_client_module.httpx,
        "AsyncClient",
        lambda **kwargs: actual_client(
            transport=httpx.MockTransport(complete), **kwargs
        ),
    )
    model = BuilderChatModel(organization_id=2, user_id="3")
    await asyncio.gather(
        model.ainvoke([HumanMessage(content="Hello")]),
        BuilderChatModel(organization_id=4, user_id="5").ainvoke(
            [HumanMessage(content="Hello")]
        ),
    )
    keys[2] = "rotated-org-two-key"
    await model.ainvoke([HumanMessage(content="Continue")])
    assert sorted(requests) == [2, 2, 4]
    minted.assert_not_awaited()


@pytest.mark.asyncio
async def test_postgres_checkpoint_survives_connections_and_excludes_concurrent_writers(
    test_engine,
    monkeypatch,
):
    from api.db import db_client
    from api.db.workflow_builder import BuilderBusy

    monkeypatch.setattr(db_client, "engine", test_engine)
    model = ScriptedModel(
        model_name="test",
        organization_id=1,
        user_id="1",
        replies=[
            tool_call(
                "ask_questions",
                {
                    "questions": [
                        {"id": "goal", "title": "What should it do?", "kind": "text"}
                    ]
                },
                "ask",
            ),
            brief_call(),
            tool_call(
                "write_workflow", {"code": "source", "expected_revision": ""}, "draft"
            ),
            AIMessage(content="Receptionist"),
        ],
    )
    session_id = uuid4()
    thread = f"workflow-builder:1:1:{session_id}"
    config = {"configurable": {"thread_id": thread}}

    def resume(current, answer):
        return BuilderStep(
            request_id=uuid4(),
            checkpoint=current["checkpoint"],
            resume={current["pending"][0]["id"]: answer},
        )

    try:
        async with db_client.builder_checkpointer(thread) as saver:
            request = BuilderStep(
                request_id=uuid4(), message="Build an agent", capability="builder"
            )
            first = await run_step(
                build_agent(model, saver, []), config, session_id, request
            )
            with pytest.raises(BuilderBusy):
                async with db_client.builder_checkpointer(thread):
                    pytest.fail("Second writer acquired the same thread")
        async with db_client.builder_checkpointer(thread) as saver:
            graph = build_agent(model, saver, [])
            restored = await run_step(graph, config, session_id, None)
            assert restored["pending"] == first["pending"]
            assert await run_step(graph, config, session_id, request) == restored
            candidate = await run_step(
                graph, config, session_id, resume(restored, {"goal": ["Qualify leads"]})
            )
            assert candidate["pending"][0]["kind"] == "plan_approval"
        # Restore the approval across connections before anything is built.
        async with db_client.builder_checkpointer(thread) as saver:
            graph = build_agent(model, saver, [])
            restored_plan = await run_step(graph, config, session_id, None)
            assert restored_plan["pending"] == candidate["pending"]
            assert len(model.seen) == 2
            candidate = await run_step(
                graph,
                config,
                session_id,
                resume(restored_plan, {"decision": "approve", "brief_revision": 1}),
            )
            assert candidate["pending"][0]["tool_name"] == "preview_workflow"
            assert candidate["proposal"] is None and candidate["mode"] == "build"
        # Restore the validated-source interrupt across another pooled connection.
        async with db_client.builder_checkpointer(thread) as saver:
            graph = build_agent(model, saver, [])
            final = await run_step(
                graph,
                config,
                session_id,
                resume(candidate, {**PREVIEW_OK, "code": "source"}),
            )
            assert not final["can_continue"]
            assert final["proposal"]["code"] == "source"
            assert final["harness_version"] == HARNESS_VERSION
            values = (await graph.aget_state(config)).values
            assert values["proposal"]["brief_revision"] == values["brief_revision"] == 1
            assert values["working_code"] == "source"
            assert any(
                message["content"] == "What should it do?: Qualify leads"
                for message in final["messages"]
            )
            assert final["messages"][-1]["receipt"] == (
                "Wrote the agent. Validated. Not tested on a call."
            )
        async with db_client.builder_checkpointer(thread) as saver:
            assert (
                await run_step(build_agent(model, saver, []), config, session_id, None)
                == final
            )
    finally:
        async with db_client.builder_checkpointer(thread) as saver:
            await saver.adelete_thread(thread)
