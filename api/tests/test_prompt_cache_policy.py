"""The layout opt-in controls cache policy across runtime, publish, and replay."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pipecat.processors.aggregators.llm_context import LLMContext

from api.schemas.prompt_preview import PromptReplayRequest
from api.schemas.workflow_configurations import PromptVariablesConfiguration
from api.services.pipecat.service_factory import create_llm_service_from_provider
from api.services.workflow.final_extraction import _close_llm
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow.prompt_preview import prewarm_published_prompts
from api.services.workflow.prompt_variables import CallContextMessage
from api.tests.conftest import DEFAULT_WORKFLOW_DEFINITION


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["google", "google_vertex", "openai"])
@pytest.mark.parametrize("mode", ["inline", "call_context"])
@pytest.mark.parametrize("disabled", [False, True])
async def test_node_setup_automatically_selects_cache_policy(
    monkeypatch, three_node_workflow, provider, mode, disabled
):
    monkeypatch.setenv("DOGRAH_PROMPT_CACHE_DISABLED", "1" if disabled else "0")
    registry = SimpleNamespace(prewarm=Mock())
    monkeypatch.setattr(
        "api.services.pipecat.gemini_prompt_cache.get_prompt_cache_registry",
        lambda: registry,
    )
    llm = create_llm_service_from_provider(
        provider=provider,
        model="gemini-3-flash-preview" if provider != "openai" else "gpt-4.1",
        api_key="test-key",
        project_id="test-project",
        location="global",
        credentials='{"key": "test"}',
    )
    engine = PipecatEngine(
        llm=llm,
        context=LLMContext(),
        workflow=three_node_workflow,
        call_context_vars={},
        workflow_run_id=1,
        prompt_variables=PromptVariablesConfiguration(mode=mode),
    )
    engine.active_agent.workflow_id = 12
    engine._get_organization_id = AsyncMock(return_value=7)
    try:
        await engine._setup_llm_context(
            three_node_workflow.nodes[three_node_workflow.start_node_id]
        )
        await asyncio.gather(*list(engine._prompt_prewarm_tasks))
        if mode == "call_context" and provider != "openai" and not disabled:
            specs = [call.args[0] for call in registry.prewarm.call_args_list]
            assert {spec.node_id for spec in specs} >= {
                three_node_workflow.start_node_id,
                *three_node_workflow.nodes[three_node_workflow.start_node_id].out,
            }
            assert all(
                spec.organization_id == 7 and spec.workflow_id == 12 for spec in specs
            )
        else:
            registry.prewarm.assert_not_called()
    finally:
        await _close_llm(llm)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["inline", "call_context"])
@pytest.mark.parametrize("node_kind", ["static", "mcp", "jinja"])
async def test_publish_uses_layout_without_a_separate_cache_flag(
    monkeypatch, mode, node_kind
):
    from api.services.workflow import prompt_preview

    monkeypatch.delenv("DOGRAH_PROMPT_CACHE_DISABLED", raising=False)
    llm = SimpleNamespace(
        configure_prompt_cache=Mock(),
        prewarm_prompt_cache=Mock(return_value=[]),
        cleanup=AsyncMock(),
    )
    create = Mock(return_value=llm)
    monkeypatch.setattr(
        "api.services.pipecat.service_factory.create_llm_service", create
    )
    monkeypatch.setattr(
        prompt_preview,
        "resolve_model_configuration",
        AsyncMock(
            return_value=SimpleNamespace(effective=SimpleNamespace(is_realtime=False))
        ),
    )
    monkeypatch.setattr(
        prompt_preview.db_client, "has_active_recordings", AsyncMock(return_value=False)
    )
    unrelated = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(
        "api.services.pipecat.prompt_cache.get_prompt_cache_registry",
        lambda: SimpleNamespace(tasks={"other-workflow": unrelated}),
    )
    graph = deepcopy(DEFAULT_WORKFLOW_DEFINITION)
    has_mcp = node_kind == "mcp"
    if node_kind == "jinja":
        graph["nodes"][0]["data"]["prompt"] = "{% if vip %}Priority{% endif %}"
    if has_mcp:
        graph["nodes"][0]["data"]["tool_uuids"] = [
            "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        ]
    monkeypatch.setattr(
        prompt_preview.db_client,
        "get_tools_by_uuids",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    tool_uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", category="mcp"
                )
            ]
            if has_mcp
            else []
        ),
    )
    definition = SimpleNamespace(
        workflow_json=graph,
        workflow_configurations={"prompt_variables": {"mode": mode}},
    )
    try:
        await asyncio.wait_for(
            prewarm_published_prompts(
                organization_id=7, workflow_id=12, definition=definition
            ),
            timeout=1,
        )
        assert not unrelated.done()
    finally:
        unrelated.cancel()
    if mode == "call_context":
        assert llm.prewarm_prompt_cache.call_count == (
            2 if node_kind == "static" else 1
        )
        if node_kind != "static":
            assert llm.prewarm_prompt_cache.call_args.kwargs["node_id"] == "2"
        assert all(
            call.kwargs["enabled"] for call in llm.configure_prompt_cache.call_args_list
        )
        llm.cleanup.assert_awaited_once()
    else:
        create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_stage", [None, "composition", "construction", "inference"]
)
async def test_replay_applies_automatic_policy_only_to_optimized_samples(
    monkeypatch, failure_stage
):
    from api.services.workflow import prompt_replay

    run = SimpleNamespace(
        id=1,
        created_at=datetime(2026, 11, 8, tzinfo=UTC),
        initial_context={"name": "Ada"},
        logs={
            "realtime_feedback_events": [
                {"type": "rtf-user-transcription", "payload": {"text": "Hello"}},
                {"type": "rtf-bot-text", "payload": {"text": "Hi"}},
            ]
        },
    )
    monkeypatch.setattr(
        prompt_replay.db_client, "get_prompt_replay_runs", AsyncMock(return_value=[run])
    )
    monkeypatch.setattr(
        prompt_replay.db_client, "has_active_recordings", AsyncMock(return_value=False)
    )
    effective = SimpleNamespace(
        is_realtime=False, model_copy=Mock(return_value=object())
    )
    monkeypatch.setattr(
        prompt_replay,
        "resolve_model_configuration",
        AsyncMock(return_value=SimpleNamespace(effective=effective)),
    )
    monkeypatch.setattr(
        prompt_replay, "preview_node_functions", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "api.services.pipecat.prompt_cache.get_prompt_cache_registry",
        lambda: SimpleNamespace(tasks={}),
    )
    services = []
    if failure_stage == "composition":
        original_compose = prompt_replay.compose_system_prompt_for_node
        failed = False

        def compose(**kwargs):
            nonlocal failed
            if not failed:
                failed = True
                raise ValueError("Invalid sample prompt")
            return original_compose(**kwargs)

        monkeypatch.setattr(prompt_replay, "compose_system_prompt_for_node", compose)
    construction_failed = False

    def create(*args, **kwargs):
        nonlocal construction_failed
        if failure_stage == "construction" and not construction_failed:
            construction_failed = True
            raise ValueError("Invalid sample client")
        llm = SimpleNamespace(
            configure_prompt_cache=Mock(),
            prewarm_prompt_cache=Mock(return_value=[]),
            cleanup=AsyncMock(),
            _update_settings=AsyncMock(),
            run_inference=AsyncMock(
                return_value='{"same_move":true,"facts_consistent":true}'
            ),
        )
        services.append(llm)
        return llm

    optimized_inferences = set()

    async def infer(llm, context):
        optimized = (
            "## CALL VARIABLES"
            in llm._update_settings.call_args.args[0].system_instruction
        )
        assert llm.configure_prompt_cache.called == optimized
        assert llm.prewarm_prompt_cache.called == optimized
        if optimized:
            optimized_inferences.add(id(llm))
            if failure_stage == "inference" and len(optimized_inferences) == 1:
                raise ValueError("Failed optimized inference")
        return {
            "text": "Hi",
            "tool_calls": [],
            "usage": {},
            "error": None,
            "ttft_seconds": 0.1,
        }

    monkeypatch.setattr(prompt_replay, "create_llm_service", create)
    monkeypatch.setattr(prompt_replay, "run_replay_inference", infer)
    result = await prompt_replay.compare_recent_prompts(
        organization_id=7,
        workflow_id=12,
        definition=SimpleNamespace(
            workflow_json=DEFAULT_WORKFLOW_DEFINITION, workflow_configurations={}
        ),
        config=PromptVariablesConfiguration(),
    )
    assert result["valid_turns"] == (0 if failure_stage else 1)
    assert result["failed_turns"] == (1 if failure_stage else 0)
    assert {
        id(service) for service in services if service.prewarm_prompt_cache.called
    } == optimized_inferences
    assert "explicit" not in PromptReplayRequest.model_json_schema()["properties"]


@pytest.mark.asyncio
async def test_realtime_agent_keeps_inline_variables(monkeypatch, three_node_workflow):
    from pipecat.tests import MockLLMService

    node = three_node_workflow.nodes[three_node_workflow.start_node_id]
    node.prompt = "Hello {{customer_name}}"
    engine = PipecatEngine(
        llm=MockLLMService(mock_chunks=[]),
        context=LLMContext(),
        workflow=three_node_workflow,
        call_context_vars={"customer_name": "Ada"},
        workflow_run_id=1,
        is_realtime=True,
        prompt_variables=PromptVariablesConfiguration(mode="call_context"),
    )
    engine._get_organization_id = AsyncMock(return_value=7)
    await engine._setup_llm_context(node)
    assert engine.active_agent.prompt_variables.mode == "inline"
    assert (
        engine.active_agent.system_prompt.split("\n\n## CURRENT TOOLS")[0]
        == "Hello Ada"
    )
    assert not any(
        isinstance(message, CallContextMessage) for message in engine.context.messages
    )


@pytest.mark.asyncio
async def test_neighbor_prewarm_continues_after_failure_and_reuses_success(monkeypatch):
    from api.services.workflow import pipecat_engine

    def compose(**kwargs):
        if kwargs["node"].id == "bad":
            raise ValueError("Invalid node")
        return SimpleNamespace(text="Static")

    monkeypatch.setattr(pipecat_engine, "compose_system_prompt_for_node", compose)
    load_tools = AsyncMock(return_value=[])
    monkeypatch.setattr(pipecat_engine, "compose_functions_for_node", load_tools)
    agent = SimpleNamespace(
        workflow=SimpleNamespace(global_node_id=None),
        prompt_variables=PromptVariablesConfiguration(mode="call_context"),
        prompt_prewarm_nodes=set(),
        llm=SimpleNamespace(prewarm_prompt_cache=Mock(return_value=[])),
    )
    node = SimpleNamespace(
        out={key: SimpleNamespace(id=key, prompt="Static") for key in ("bad", "good")}
    )
    engine = SimpleNamespace(_format_prompt=lambda value: value, _has_recordings=False)
    await PipecatEngine._prewarm_reachable_prompts(engine, agent, node, None)
    await PipecatEngine._prewarm_reachable_prompts(engine, agent, node, None)
    assert [call.kwargs["node"].id for call in load_tools.await_args_list] == [
        "bad",
        "good",
        "bad",
    ]
    assert agent.prompt_prewarm_nodes == {"good"}
    assert agent.llm.prewarm_prompt_cache.call_args.kwargs["node_id"] == "good"


@pytest.mark.asyncio
@pytest.mark.parametrize("times_out", [False, True])
async def test_jinja_call_context_node_renders_for_caller_without_prewarming(
    three_node_workflow,
    monkeypatch,
    times_out,
):
    from api.services.workflow.dto import ExtractionVariableDTO
    from pipecat.tests import MockLLMService

    source = three_node_workflow.nodes[three_node_workflow.start_node_id]
    node = next(iter(source.out.values()))
    node.prompt = "{% if vip and gathered_context.vip and not initial_context.vip %}Priority{% else %}Standard{% endif %}"
    llm = MockLLMService(mock_chunks=[])
    llm.configure_prompt_cache = Mock()
    llm.prewarm_prompt_cache = Mock()
    engine = PipecatEngine(
        llm=llm,
        context=LLMContext(),
        workflow=three_node_workflow,
        call_context_vars={"vip": False},
        workflow_run_id=1,
        prompt_variables=PromptVariablesConfiguration(mode="call_context"),
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def extract(*args):
        started.set()
        await release.wait()
        return {"vip": True}

    source.extraction_enabled = True

    source.extraction_variables = [
        ExtractionVariableDTO(name="vip", type="boolean", prompt="Identify VIP")
    ]
    engine._variable_extraction_manager = SimpleNamespace(_perform_extraction=extract)
    await engine._perform_variable_extraction_if_needed(source, run_in_background=True)
    await asyncio.wait_for(started.wait(), 2)
    extraction = next(iter(engine._pending_extraction_tasks))
    if times_out:
        monkeypatch.setattr(
            "api.services.workflow.pipecat_engine.PROMPT_EXTRACTION_WAIT_SECONDS", 0
        )
    prepare = asyncio.create_task(engine._setup_llm_context(node))
    await asyncio.sleep(0)
    assert not prepare.done()
    try:
        if not times_out:
            release.set()
        await asyncio.wait_for(prepare, 5)
        assert engine.active_agent.system_prompt.split("\n\n## CURRENT TOOLS")[0] == (
            "Standard" if times_out else "Priority"
        )
        if times_out:
            assert not extraction.done()
    finally:
        release.set()
        await asyncio.wait_for(extraction, 5)
    assert engine._gathered_context["vip"] is True
    assert llm.configure_prompt_cache.call_args.kwargs["enabled"] is False
    llm.prewarm_prompt_cache.assert_not_called()
