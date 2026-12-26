"""Contracts shared by external MCP harnesses and the in-app builder."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp import Client
from langchain_core.messages import AIMessage

from api.mcp_server.auth import builder_mcp_user
from api.mcp_server.server import mcp
from api.mcp_server.ts_bridge import parse_code
from api.services.voice_prompting_guide import (
    get_topic,
    list_topic_index,
    render_guide,
)
from api.services.workflow import authoring
from api.services.workflow.authoring import (
    authoring_stage,
    render_authoring_instructions,
)
from api.services.workflow.authoring.contracts import AuthoringStage
from api.services.workflow.authoring.sdk_reference import (
    CORE_NODE_TYPES,
    core_sdk_reference,
)
from api.services.workflow.builder import call_builder_tool
from api.services.workflow.builder_runtime import registry
from api.services.workflow.builder_runtime.agent import builder_instructions
from api.services.workflow.dto import ReactFlowDTO
from api.services.workflow.lint import lint_workflow
from api.services.workflow.workflow_graph import WorkflowGraph
from api.tests.support.builder_harness import SPECS, Conversation, brief_call

AUTHORING = Path(authoring.__file__).parent
# What external MCP hosts and the in-app builder are both told.
SHARED_GUIDANCE = {
    "boundaries": (AUTHORING / "common.md").read_text(encoding="utf-8").strip(),
    "SDK source rules": (AUTHORING / "source.md").read_text(encoding="utf-8").strip(),
    "core SDK reference": core_sdk_reference(),
}
# Tools of the previous builder that were removed on purpose.
REMOVED_BUILDER_TOOLS = (
    "propose_workflow",
    "propose_tool",
    "propose_tool_edit",
    "request_clarification",
    "read_conversation",
    "test_workflow_scenario",
)


@pytest.mark.asyncio
async def test_mcp_serves_stage_guidance_and_the_builder_shares_its_rules():
    assert {stage.value for stage in AuthoringStage} == {
        "build_requirements",
        "build",
        "review",
    }
    core = render_authoring_instructions("").strip()
    async with Client(mcp) as client:
        instructions = client.instructions
    assert instructions is not None
    assert instructions.startswith(core)
    assert "@dograh/sdk" not in core
    assert "get_workflow_authoring_guide" in core
    # Interface-specific capabilities must not leak across bootstrap boundaries.
    # What the in-app builder reads: its own prompt.
    prompt = builder_instructions(SPECS, "builder")
    for name in ("write_workflow", "patch_workflow", "submit_brief", "load_toolkit"):
        assert f"`{name}`" in prompt and name not in instructions
    for name in ("create_workflow", "save_workflow", "get_workflow_authoring_guide"):
        assert name in instructions and name not in prompt
    token = builder_mcp_user.set(SimpleNamespace(id=3, selected_organization_id=27))
    try:
        async with Client(mcp) as client:
            removed = await client.call_tool(
                "get_workflow_authoring_guide", {"stage": "plan"}, raise_on_error=False
            )
            assert removed.is_error
            for stage in AuthoringStage:
                result = (
                    await client.call_tool(
                        "get_workflow_authoring_guide", {"stage": stage.value}
                    )
                ).data
                assert result == authoring_stage(stage)
                assert result["output_schema"]["required"]
                if stage == AuthoringStage.build_requirements:
                    assert "open_questions" not in result["output_schema"]["properties"]
                if stage != AuthoringStage.build:
                    assert "@dograh/sdk" not in result["instructions"]
    finally:
        builder_mcp_user.reset(token)
    # The in-app builder is told the same boundaries, source rules and SDK
    # reference as an external host building an agent.
    external = authoring_stage(AuthoringStage.build)["instructions"]
    for name, text in SHARED_GUIDANCE.items():
        assert text in external, name
        assert prompt.count(text) == 1, name


@pytest.mark.parametrize("stage", list(AuthoringStage))
def test_creation_guidance_has_no_catalog_discovery_or_integration_node_schemas(stage):
    instructions = authoring_stage(stage)["instructions"]
    for name in (
        "list_node_types",
        "get_node_type",
        "list_documents",
        "list_credentials",
        "list_recordings",
        "list_tools",
        "noveum",
        "tuner",
    ):
        assert name not in instructions
    if stage in (AuthoringStage.build, AuthoringStage.review):
        for name in CORE_NODE_TYPES:
            assert f"{name}({{" in instructions
        assert "extraction_enabled?: boolean" in instructions
        assert 'type: "string" | "number" | "boolean"' in instructions
    if stage == AuthoringStage.build:
        assert "get_voice_prompting_guide" in instructions


def test_only_iteration_build_and_review_expose_resource_guidance():
    for stage in AuthoringStage:
        instructions = authoring_stage(stage, iteration=True)["instructions"]
        assert ("`list_credentials`" in instructions) == (
            stage in (AuthoringStage.build, AuthoringStage.review)
        )


def test_each_specialist_has_its_own_prompt_and_they_share_one_set_of_rules():
    prompts = {
        item.name: builder_instructions(SPECS, item.name)
        for item in registry.SPECIALISTS
    }
    titles = {
        "assistant": "# Dograh assistant",
        "builder": "# Dograh agent builder",
        "calls": "# Dograh calls specialist",
        "telephony": "# Dograh telephony specialist",
        "voice": "# Dograh voice and model specialist",
        "integrations": "# Dograh integrations specialist",
        "knowledge": "# Dograh knowledge specialist",
    }
    assert set(prompts) == set(titles)
    for name, prompt in prompts.items():
        # The same text whatever the conversation is doing, so it can be cached.
        assert builder_instructions(list(reversed(SPECS)), name) == prompt
        assert prompt.startswith(titles[name])
        for tool in (
            "search_docs",
            "list_workflows",
            "get_workflow",
            "hand_over",
            "read_past_conversation",
            "open_support",
        ):
            assert f"`{tool}`" in prompt, (name, tool)
        for removed in REMOVED_BUILDER_TOOLS:
            assert removed not in prompt
        assert "Still to configure" not in prompt
        assert "[[" not in prompt
    assistant, builder = prompts["assistant"], prompts["builder"]
    # Nothing about how a specialist does its work is in the assistant's, so
    # no request is pushed toward a build. It knows who does what.
    for text in (
        "write_workflow",
        "submit_brief",
        "CallBrief",
        "wf.edge",
        "{{",
        "get_telephony_status",
        "list_calls",
        "create_tool",
        "update_agent_settings",
    ):
        assert text not in assistant
    assert "## Work out what is being asked" in assistant
    # How to build is in the builder's and in no other.
    assert "## Plan a new agent" in builder and "## Change the open agent" in builder
    for name in (
        "ask_questions",
        "submit_brief",
        "write_workflow",
        "patch_workflow",
        "preview_workflow",
    ):
        assert f"`{name}`" in builder
    assert "wf.edge" in builder and "{{first_name | there}}" in builder
    for name, prompt in prompts.items():
        if name != "builder":
            assert "wf.edge" not in prompt and "## Plan a new agent" not in prompt
    # A specialist's own tools are named in its prompt and in no other.
    own = {
        "calls": "get_call_stats",
        "telephony": "get_telephony_status",
        "voice": "update_agent_settings",
        "knowledge": "list_documents",
        "integrations": "create_tool",
    }
    for name, tool in own.items():
        for other, prompt in prompts.items():
            assert (f"`{tool}`" in prompt) == (other == name), (tool, other)
    # The integrations specialist always reads how to use the tools pack. The
    # builder reads it when it loads the toolkit, with how to give the agent a
    # tool added.
    tools = registry.pack("tools_integrations")
    assert tools.howto() in prompts["integrations"]
    assert tools.howto("builder").startswith(tools.howto())
    assert "tool_uuids" in tools.howto("builder")
    assert "tool_uuids" not in tools.howto()
    # The rules all follow are written once and are the same in each. Only
    # the list of who else there is differs, and the builder's toolkits.
    for prompt in prompts.values():
        for start, end in (
            ("## The open agent", "## Handing over"),
            ("Not available here:", None),
        ):
            section = builder[
                builder.index(start) : builder.index(end) if end else None
            ]
            assert section in prompt
    for name in REMOVED_BUILDER_TOOLS:
        assert all(name not in pack.howto("builder") for pack in registry.PACKS)


@pytest.mark.asyncio
async def test_shared_syntax_example_passes_the_real_parser_and_graph_validation():
    pattern = r"```typescript\n(.*?)```"
    examples = re.findall(pattern, authoring_stage("build")["instructions"], re.DOTALL)
    assert examples
    # The in-app builder is shown the same example, so it is checked once.
    assert (
        re.findall(pattern, builder_instructions(SPECS, "builder"), re.DOTALL)
        == examples
    )
    for example in examples:
        parsed = await parse_code(example)
        assert parsed["ok"], parsed
        WorkflowGraph(ReactFlowDTO.model_validate(parsed["workflow"]))
        assert lint_workflow(parsed["workflow"])[0] == []


@pytest.mark.asyncio
async def test_voice_guide_returns_content_directly_and_advertises_topics():
    token = builder_mcp_user.set(SimpleNamespace(id=3, selected_organization_id=27))
    try:
        async with Client(mcp) as client:
            spec = next(
                tool
                for tool in await client.list_tools()
                if tool.name == "get_voice_prompting_guide"
            )
            assert set(spec.input_schema["properties"]) == {"topic"}
            assert not spec.input_schema.get("required")
            full = (await client.call_tool("get_voice_prompting_guide", {})).data
            assert full == {"content": render_guide()}
            for entry in list_topic_index():
                assert (
                    entry["id"]
                    in spec.input_schema["properties"]["topic"]["description"]
                )
                topic = get_topic(entry["id"])
                assert full["content"].count(topic.content.strip()) == 1

            focused = (
                await client.call_tool(
                    "get_voice_prompting_guide", {"topic": "tool_calls"}
                )
            ).data
            assert focused == {"content": render_guide("tool_calls")}
            assert get_topic("tool_calls").content.strip() in focused["content"]
            assert (
                get_topic("common_guidelines").content.strip() not in focused["content"]
            )

            invalid = await client.call_tool(
                "get_voice_prompting_guide", {"topic": "unknown"}, raise_on_error=False
            )
            assert invalid.is_error
            error = " ".join(block.text for block in invalid.content)
            assert "Unknown voice-prompting topic" in error
            assert all(entry["id"] in error for entry in list_topic_index())
    finally:
        builder_mcp_user.reset(token)


@pytest.mark.asyncio
async def test_topic_changes_reach_mcp_builder_relay_and_the_approved_brief(
    monkeypatch,
):
    topic = get_topic("common_guidelines")
    monkeypatch.setattr(topic, "content", "Updated canonical global template.")
    token = builder_mcp_user.set(SimpleNamespace(id=3, selected_organization_id=27))
    try:
        async with Client(mcp) as client:
            for arguments in ({}, {"topic": topic.id}):
                external = (
                    await client.call_tool("get_voice_prompting_guide", arguments)
                ).data
                builder = await call_builder_tool(
                    client, "get_voice_prompting_guide", arguments
                )
                assert external == builder
                assert topic.content in builder["content"]
    finally:
        builder_mcp_user.reset(token)
    # A new agent is written from the guide, handed over once with the brief.
    conversation = Conversation([brief_call(), AIMessage(content="Which greeting?")])
    await conversation.step(message="Build a receptionist")
    planning = conversation.model.seen[0]
    assert all(topic.content not in str(message.content) for message in planning)
    await conversation.approve()
    building = conversation.model.seen[1]
    assert sum(render_guide() in str(message.content) for message in building) == 1
    assert sum(str(m.content).count(topic.content) for m in building) == 1
    # Planning and edits fetch only what they need: no prompt carries the guide.
    for agent in ("assistant", "builder"):
        assert topic.content not in builder_instructions(SPECS, agent)


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", [None, "tool_calls"])
async def test_saved_builder_guide_requests_accept_legacy_arguments(topic):
    arguments = {"stage": "create", "node_type": "agentNode"}
    if topic is not None:
        arguments["topic"] = topic
    original = arguments.copy()
    token = builder_mcp_user.set(SimpleNamespace(id=3, selected_organization_id=27))
    try:
        async with Client(mcp) as client:
            result = await call_builder_tool(
                client, "get_voice_prompting_guide", arguments
            )
        assert result == {"content": render_guide(topic)}
        assert arguments == original
    finally:
        builder_mcp_user.reset(token)
