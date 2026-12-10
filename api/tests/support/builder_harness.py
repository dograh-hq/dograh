"""Shared pieces for exercising the builder loop with a scripted model."""

from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field

from api.services.workflow.builder_runtime.agent import build_agent
from api.services.workflow.builder_runtime.model import BuilderChatModel
from api.services.workflow.builder_runtime.registry import relayed_tool_names
from api.services.workflow.builder_runtime.schemas import BuilderStep
from api.services.workflow.builder_runtime.service import run_step
from api.tests.support.workflow_authoring import BRIEF

PREVIEW_OK = {
    "valid": True,
    "name": "Receptionist",
    "workflow": {"nodes": [], "edges": []},
    "warnings": [],
    "rendered": [],
}


# Tools that cannot run without an agent, as the MCP server declares them.
NEEDS_AGENT = frozenset(
    {"list_calls", "get_call_stats", "get_agent_settings", "get_workflow"}
)


def spec(name: str, **properties) -> dict:
    return {
        "name": name,
        "description": name,
        "inputSchema": {
            "type": "object",
            "properties": {"workflow_id": {"type": "integer"}, **properties},
            "required": ["workflow_id"] if name in NEEDS_AGENT else [],
        },
    }


# Every MCP tool the builder may run, as a deployment would list them.
SPECS = [spec(name) for name in sorted(relayed_tool_names())]


class ScriptedModel(BuilderChatModel):
    replies: list[AIMessage] = Field(default_factory=list)
    seen: list = Field(default_factory=list)
    seen_tools: list = Field(default_factory=list)

    async def _agenerate(self, messages, **kwargs):
        self.seen.append(messages)
        self.seen_tools.append(kwargs.get("tools", []))
        return ChatResult(generations=[ChatGeneration(message=self.replies.pop(0))])

    def tool_names(self, index: int = -1) -> list[str]:
        return [item["function"]["name"] for item in self.seen_tools[index]]

    def tool_results(self, index: int = -1) -> list[ToolMessage]:
        return [m for m in self.seen[index] if isinstance(m, ToolMessage)]


def tool_call(name, args, call_id):
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def tool_calls(*calls: AIMessage) -> AIMessage:
    """Several calls in one model reply."""
    return AIMessage(
        content="", tool_calls=[call for item in calls for call in item.tool_calls]
    )


def brief_call(brief=None, call_id="brief"):
    return tool_call("submit_brief", {"brief": brief or BRIEF}, call_id)


class Conversation:
    """One conversation driven step by step, rebuilding the graph like a new worker."""

    def __init__(self, replies, specs=None, saver=None, routed=False):
        # A conversation opens with the assistant, which routes it. Most tests
        # are about the builder's work, so unless a test asks for the routed
        # start its first message taps the choice to build.
        self.routed = routed
        self.model = ScriptedModel(organization_id=12, user_id="3", replies=replies)
        self.saver = saver or InMemorySaver()
        self.specs = SPECS if specs is None else specs
        self.session = uuid4()
        self.config = {"configurable": {"thread_id": str(self.session)}}
        self.current = {"checkpoint": None}

    async def step(self, **kwargs):
        if (
            not self.routed
            and self.current["checkpoint"] is None
            and kwargs.get("message")
        ):
            kwargs.setdefault("capability", "builder")
        self.graph = build_agent(self.model, self.saver, self.specs)
        self.current = await run_step(
            self.graph,
            self.config,
            self.session,
            BuilderStep(
                request_id=uuid4(),
                checkpoint=self.current["checkpoint"],
                tools=self.specs,
                **kwargs,
            ),
        )
        return self.current

    async def resume(self, result):
        return await self.step(resume={self.current["pending"][0]["id"]: result})

    async def approve(self):
        pending = self.current["pending"][0]
        assert pending["kind"] == "plan_approval"
        return await self.resume(
            {"decision": "approve", "brief_revision": pending["brief_revision"]}
        )

    async def decide(self, decision="approve", feedback=""):
        pending = self.current["pending"][0]
        assert pending["kind"] == "approval", pending
        return await self.resume({"decision": decision, "feedback": feedback})

    async def validate(self, code="first source", **result):
        pending = self.current["pending"][0]
        assert pending["tool_name"] == "preview_workflow", pending
        return await self.resume({**PREVIEW_OK, "code": code, **result})

    async def relay(self, result):
        pending = self.current["pending"][0]
        assert pending["kind"] == "mcp", pending
        return await self.resume(result)

    async def state(self):
        return (await self.graph.aget_state(self.config)).values

    def pending_tool(self) -> str | None:
        pending = self.current["pending"]
        return pending[0].get("tool_name") if pending else None
