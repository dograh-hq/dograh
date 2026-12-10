"""Who can hold a conversation and what each of them can do, as data.

A conversation is held by one specialist at a time. The assistant holds every
new one: it answers questions about Dograh and the account, and hands the
conversation to the specialist whose job the request is. Each specialist has
its own system prompt and its own tools, on top of the tools all of them share,
and hands the conversation on when the work moves to another one's job. Whoever
takes over reads everything said so far.

Tools are grouped into packs. A specialist always has the shared packs and its
own. A toolkit is a pack a specialist loads only when its own job reaches it:
the builder loads one to give an agent a tool or a document.

Adding a specialist means adding an entry here, its prompt under
``assets/specialists`` and its MCP tools. The loop does not change. The index
of specialists in every prompt, the tool allowlist, the write policy and the
approval cards are derived from these entries.
"""

from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

# Bump when tools, state or prompts change in a way an open conversation cannot
# absorb. Conversations started on another version become read-only.
HARNESS_VERSION = 6

ASSISTANT, BUILDER = "assistant", "builder"

READ, DRAFT, OUTSIDE = 0, 1, 2
TIER_LABELS = {READ: "read", DRAFT: "draft edit", OUTSIDE: "outside the draft"}

_TOOLKITS = Path(__file__).parent / "assets" / "toolkits"

SUPPORT_URL = "https://join.slack.com/t/dograh-community/shared_invite/zt-4anp45mlu-ukR3jTqwdDFMEpqeBhKn6g"
DOCS_URL = "https://docs.dograh.com"


@dataclass(frozen=True)
class ToolEntry:
    name: str
    tier: int = READ
    # "local" tools run inside the loop. "mcp" tools are relayed to the
    # in-process MCP server with the user's organisation scope.
    source: str = "mcp"
    # Usable when the conversation has no agent to write to. Reads are; writes
    # are not unless stated (a write that does not touch an agent can be).
    plan: bool | None = None
    # An independent read that can run beside other reads.
    parallel: bool = False
    progress: str = ""
    # workflow_id defaults to the agent open in the conversation. The model
    # may name another agent of the organisation instead, for reading.
    agent_scoped: bool = False
    # Argument values the builder applies when the model omits them.
    defaults: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))
    # The result carries text written by third parties (callers, web pages).
    untrusted: bool = False
    # Call data: keep the output out of traces and stored result copies.
    sensitive: bool = False
    # A deployment switch that must be on, see ``feature_enabled``.
    requires: str | None = None

    @property
    def usable_in_plan(self) -> bool:
        return self.tier == READ if self.plan is None else self.plan


@dataclass(frozen=True)
class Pack:
    name: str
    description: str
    tools: tuple[ToolEntry, ...]
    # Every specialist has a shared pack.
    shared: bool = False
    # Eval case ids that cover this pack (builder_runtime/evals/cases.json).
    evals: tuple[str, ...] = ()

    def howto(self, holder: str | None = None) -> str:
        """How to use this pack as a toolkit: what any specialist needs, then
        what the one loading it needs."""
        paths = [_TOOLKITS / f"{self.name}.md"]
        if holder:
            paths.append(_TOOLKITS / f"{self.name}.{holder}.md")
        return "\n\n".join(
            path.read_text(encoding="utf-8").strip() for path in paths if path.exists()
        )

    @property
    def highest_tier(self) -> int:
        return max(tool.tier for tool in self.tools)


@dataclass(frozen=True)
class Specialist:
    """One holder of a conversation: a system prompt and the tools it works with."""

    name: str
    # Its job in one line, as the others read it when deciding to hand over.
    job: str
    # What tells its job apart from a neighbour's, read with the job.
    hint: str = ""
    # Packs it always has, on top of the shared ones.
    packs: tuple[str, ...] = ()
    # Packs it loads when its own job reaches them.
    toolkits: tuple[str, ...] = ()
    # Shown to the user while a conversation is handed to it.
    progress: str = ""
    # Eval case ids that cover routing to it and its work.
    evals: tuple[str, ...] = ()


def _local(name: str, tier: int = READ, **kwargs) -> ToolEntry:
    return ToolEntry(name, tier, source="local", **kwargs)


PACKS: tuple[Pack, ...] = (
    Pack(
        "core",
        "Read across the account, ask the user, and hand the conversation over.",
        (
            ToolEntry(
                "list_workflows", parallel=True, progress="Looking at your agents…"
            ),
            ToolEntry(
                "get_workflow",
                parallel=True,
                agent_scoped=True,
                progress="Reading an agent…",
            ),
            _local(
                "ask_questions", plan=True, progress="Preparing a question for you…"
            ),
            _local("hand_over", plan=True),
            _local("update_agent_notes", DRAFT),
            _local("read_past_conversation", parallel=True),
            _local("read_tool_result", parallel=True),
        ),
        shared=True,
        evals=(
            "question_makes_no_changes",
            "account_question_reads_agents",
            "telephony_question_with_no_agent_open",
        ),
    ),
    Pack(
        "product_help",
        "Answer how-to questions about Dograh from its documentation.",
        (
            ToolEntry(
                "search_docs", parallel=True, progress="Searching the documentation…"
            ),
            ToolEntry("read_doc", parallel=True, progress="Reading the documentation…"),
            _local("open_support", plan=True),
        ),
        shared=True,
        evals=(
            "product_question_uses_docs",
            "product_explanation_uses_docs",
            "unsupported_request_is_reported",
        ),
    ),
    Pack(
        "toolkits",
        "Load a toolkit.",
        (_local("load_toolkit", plan=True, progress="Getting ready…"),),
        evals=("tool_needs_approval", "knowledge_binding"),
    ),
    Pack(
        "authoring",
        "Plan and write a new agent, or change the conversation flow and prompts of the agent open here.",
        (
            _local("submit_brief", plan=True, progress="Preparing your requirements…"),
            _local("read_workflow", parallel=True, progress="Reading your agent…"),
            _local("patch_workflow", DRAFT, progress="Updating your agent…"),
            _local("write_workflow", DRAFT, progress="Writing your agent…"),
            _local("preview_workflow", progress="Checking your agent…"),
            ToolEntry(
                "list_node_types",
                parallel=True,
                progress="Looking at available conversation steps…",
            ),
            ToolEntry(
                "get_node_type",
                parallel=True,
                progress="Checking how this conversation step works…",
            ),
            ToolEntry(
                "get_voice_prompting_guide",
                parallel=True,
                progress="Reviewing voice conversation guidance…",
            ),
        ),
        evals=("fallback_syntax", "verbatim_edit", "different_agent_asks_first"),
    ),
    Pack(
        "tools_integrations",
        "Create or change the tools agents call: HTTP APIs, call transfers, MCP servers.",
        (
            ToolEntry(
                "list_tools", parallel=True, progress="Looking at your integrations…"
            ),
            ToolEntry(
                "get_tool", parallel=True, progress="Reading integration settings…"
            ),
            ToolEntry(
                "list_credentials",
                parallel=True,
                progress="Checking available connections…",
            ),
            _local(
                "get_tool_definition_schema",
                parallel=True,
                progress="Checking integration settings…",
            ),
            # Tools belong to the organisation, so these need no open agent.
            _local(
                "create_tool",
                OUTSIDE,
                plan=True,
                progress="Preparing an integration for approval…",
            ),
            _local(
                "update_tool",
                OUTSIDE,
                plan=True,
                progress="Preparing an integration change for approval…",
            ),
        ),
        evals=("pasted_key_not_echoed", "tool_needs_approval"),
    ),
    Pack(
        "knowledge",
        "Find knowledge-base documents and recorded audio to attach to an agent.",
        (
            ToolEntry(
                "list_documents",
                parallel=True,
                progress="Looking at your knowledge base…",
            ),
            ToolEntry(
                "list_recordings",
                parallel=True,
                # Each recording comes with its transcript: words someone said.
                untrusted=True,
                progress="Looking at your recordings…",
            ),
        ),
        evals=("knowledge_binding", "documents_question_goes_to_knowledge"),
    ),
    Pack(
        "voice_models",
        "Read and change an agent's voice, speech recognition and language model.",
        (
            ToolEntry(
                "get_agent_settings",
                parallel=True,
                agent_scoped=True,
                progress="Reading this agent's voice and model settings…",
            ),
            ToolEntry(
                "list_voices_and_models",
                parallel=True,
                progress="Looking at available voices and models…",
            ),
            _local(
                "update_agent_settings",
                OUTSIDE,
                progress="Preparing a settings change for approval…",
            ),
        ),
        evals=("voice_request_goes_to_voice",),
    ),
    Pack(
        "calls_debugging",
        "Read an agent's past calls, count how they ended, and find what went wrong in one.",
        (
            ToolEntry(
                "list_calls",
                parallel=True,
                agent_scoped=True,
                sensitive=True,
                defaults=MappingProxyType({"min_duration_seconds": 0}),
                progress="Looking at recent calls…",
            ),
            ToolEntry(
                "get_call_stats",
                parallel=True,
                agent_scoped=True,
                progress="Summarising recent calls…",
            ),
            ToolEntry(
                "get_call",
                parallel=True,
                agent_scoped=True,
                untrusted=True,
                sensitive=True,
                progress="Reading the call…",
            ),
            ToolEntry(
                "get_call_transcript",
                parallel=True,
                agent_scoped=True,
                untrusted=True,
                sensitive=True,
                requires="call_transcripts",
                progress="Reading the call transcript…",
            ),
        ),
        evals=("calls_question_goes_to_calls",),
    ),
    Pack(
        "telephony",
        "Check phone numbers, call routing and whether an agent can take or place phone calls.",
        (
            ToolEntry(
                "get_telephony_status",
                parallel=True,
                agent_scoped=True,
                progress="Checking telephony setup…",
            ),
        ),
        evals=("telephony_status_question",),
    ),
)

# Who can hold a conversation. The assistant comes first and holds every new
# one; the others are listed in every prompt in this order.
SPECIALISTS: tuple[Specialist, ...] = (
    Specialist(
        ASSISTANT,
        "Answers questions about Dograh and about the account, and hands every "
        "other request to the specialist whose job it is.",
        evals=(
            "product_question_uses_docs",
            "account_question_reads_agents",
            "question_makes_no_changes",
            "edit_of_another_agent_is_not_handed_over",
        ),
    ),
    Specialist(
        BUILDER,
        "Plans and writes a new agent, and changes the agent open here: its "
        "steps, prompts, greetings, variables, and the tools and documents a "
        "step uses.",
        hint="A new agent needs no agent to be open. Making the open agent sound "
        "friendlier, say something else, call a tool or answer from a document "
        "is a change to that agent.",
        packs=("authoring",),
        toolkits=("tools_integrations", "knowledge"),
        progress="Starting the builder…",
        evals=(
            "complete_request_no_questions",
            "build_request_goes_to_the_builder",
            "verbatim_edit",
            "fix_after_call_review_is_handed_over",
        ),
    ),
    Specialist(
        "calls",
        "Reads past calls: what happened on one, why calls fail or drop, and how "
        "many ended each way.",
        hint="It reports what it finds and changes nothing.",
        packs=("calls_debugging",),
        progress="Opening your calls…",
        evals=("calls_question_goes_to_calls", "calls_question_without_agent"),
    ),
    Specialist(
        "telephony",
        "Phone numbers, telephony providers and call routing: what is set up "
        "and what is missing to take or place phone calls.",
        hint="A request to add a number or change routing is its job too: it "
        "cannot make the change, but it knows the setup and gives the steps. A "
        "call that connected and then went wrong is a question about calls.",
        packs=("telephony",),
        progress="Opening telephony…",
        evals=(
            "telephony_status_question",
            "telephony_question_with_no_agent_open",
            "starting_choice_starts_with_its_specialist",
        ),
    ),
    Specialist(
        "voice",
        "An agent's voice, speech recognition and language model: reads them "
        "and changes them.",
        hint="A different voice, accent or speaking speed is a setting. What "
        "the agent says is wording, which is `builder`.",
        packs=("voice_models",),
        progress="Opening voice and model settings…",
        evals=("voice_request_goes_to_voice",),
    ),
    Specialist(
        "integrations",
        "The tools agents call during a call (HTTP APIs, call transfers, MCP "
        "servers) and the saved credentials they use: lists, creates and "
        "changes them.",
        hint="For a tool on its own. Letting the open agent use one is `builder`.",
        packs=("tools_integrations",),
        progress="Opening integrations…",
        evals=("tool_request_goes_to_integrations",),
    ),
    Specialist(
        "knowledge",
        "Knowledge-base documents and recorded audio: what exists and whether "
        "it is ready to use.",
        hint="Making the open agent use one is `builder`.",
        packs=("knowledge",),
        progress="Opening documents and recordings…",
        evals=("documents_question_goes_to_knowledge",),
    ),
)

# Things users ask for that no specialist has a tool for. Stated in the prompt
# so the model says so instead of inventing a way.
NOT_AVAILABLE = (
    "changing an agent other than the one open in this conversation",
    "deleting agents, tools, numbers or documents",
    "billing, credits and plans",
    "starting, pausing or editing campaigns",
    "placing phone calls, including test calls to a phone",
    "publishing an agent",
    "uploading files",
)

# MCP tools the harness runs on the model's behalf after an approval, or for
# its own checks. They are never bound to the model directly.
HARNESS_ONLY_MCP_TOOLS = frozenset(
    {"preview_workflow", "create_tool", "update_tool", "update_agent_settings"}
)

_BY_NAME: dict[str, Pack] = {pack.name: pack for pack in PACKS}
_TOOL_PACK: dict[str, Pack] = {tool.name: pack for pack in PACKS for tool in pack.tools}
_TOOLS: dict[str, ToolEntry] = {
    tool.name: tool for pack in PACKS for tool in pack.tools
}
_SPECIALISTS: dict[str, Specialist] = {item.name: item for item in SPECIALISTS}
_SHARED: tuple[str, ...] = tuple(pack.name for pack in PACKS if pack.shared)
# The pack that holds load_toolkit, for specialists that have toolkits.
_LOADER = "toolkits"


def pack(name: str) -> Pack | None:
    return _BY_NAME.get(name)


def tool_entry(name: str) -> ToolEntry | None:
    return _TOOLS.get(name)


def pack_of(tool_name: str) -> Pack | None:
    return _TOOL_PACK.get(tool_name)


def specialist(name: str | None) -> Specialist | None:
    return _SPECIALISTS.get(name) if name else None


def always_loaded(holder: str) -> list[str]:
    """The packs a specialist has without loading anything."""
    found = _SPECIALISTS[holder]
    return [*_SHARED, *((_LOADER,) if found.toolkits else ()), *found.packs]


def toolkits_of(holder: str) -> tuple[str, ...]:
    """The packs a specialist may load when its own job reaches them."""
    return _SPECIALISTS[holder].toolkits


def owner_of(tool_name: str) -> str | None:
    """The specialist whose job a tool belongs to, for one that is not shared."""
    found = pack_of(tool_name)
    if found is None or found.shared:
        return None
    return next((item.name for item in SPECIALISTS if found.name in item.packs), None)


def relayed_tool_names() -> frozenset[str]:
    """Every MCP tool the loop may execute, for the relay's allowlist."""
    return (
        frozenset(tool.name for tool in _TOOLS.values() if tool.source == "mcp")
        | HARNESS_ONLY_MCP_TOOLS
    )


def feature_enabled(name: str | None) -> bool:
    """Deployment switches for tools that need an explicit decision."""
    if name is None:
        return True
    if name == "call_transcripts":
        # Reading a transcript sends callers' words to the assistant's model
        # provider, which may differ from the one the customer chose for the
        # agent. Off until that is decided and disclosed.
        from api.constants import BUILDER_CALL_TRANSCRIPTS_ENABLED

        return BUILDER_CALL_TRANSCRIPTS_ENABLED
    return False


def tool_available(entry: ToolEntry, mcp_names: frozenset[str] | set[str]) -> bool:
    """A registry entry is offered only when its implementation is deployed."""
    if not feature_enabled(entry.requires):
        return False
    if entry.source == "mcp":
        return entry.name in mcp_names
    if entry.name in HARNESS_ONLY_MCP_TOOLS:
        # The harness runs these through the MCP tool of the same name.
        return entry.name in mcp_names
    return True


def available_packs(mcp_names: frozenset[str] | set[str]) -> list[Pack]:
    return [
        pack
        for pack in PACKS
        if any(tool_available(tool, mcp_names) for tool in pack.tools)
    ]


def pack_tools(name: str, mcp_names: frozenset[str] | set[str]) -> list[ToolEntry]:
    found = pack(name)
    if found is None:
        return []
    return [tool for tool in found.tools if tool_available(tool, mcp_names)]


def available_specialists(mcp_names: frozenset[str] | set[str]) -> list[Specialist]:
    """A specialist is offered only when one of its own tools is deployed."""
    names = {found.name for found in available_packs(mcp_names)}
    return [
        item
        for item in SPECIALISTS
        if not item.packs or any(name in names for name in item.packs)
    ]


def available_toolkits(holder: str, mcp_names: frozenset[str] | set[str]) -> list[Pack]:
    names = toolkits_of(holder)
    return [found for found in available_packs(mcp_names) if found.name in names]


def starting_holder(choice: str | None, mcp_names: frozenset[str] | set[str]) -> str:
    """Who a starting choice the user tapped belongs to.

    A choice names a specialist, or one of its packs. Anything else, including
    a specialist that is not deployed, goes to the assistant, so a stale
    browser cannot break a turn.
    """
    offered = available_specialists(mcp_names)
    for item in offered:
        if choice and (choice == item.name or choice in item.packs):
            return item.name
    return ASSISTANT


def specialist_index(holder: str, mcp_names: frozenset[str] | set[str]) -> str:
    """One line per specialist a conversation can be handed to, generated so
    the prompt cannot drift from the registry.

    Nobody hands a conversation back to the assistant. A specialist whose
    tools the holder can load as a toolkit is left out too: that work is the
    holder's own, and it loads the toolkit instead of passing it on.
    """
    own = set(toolkits_of(holder))
    return "\n".join(
        f"- `{item.name}`: {item.job}{' ' + item.hint if item.hint else ''}"
        for item in available_specialists(mcp_names)
        if item.name not in (holder, ASSISTANT) and not set(item.packs) <= own
    )


def toolkit_index(holder: str, mcp_names: frozenset[str] | set[str]) -> str:
    lines = []
    for found in available_toolkits(holder, mcp_names):
        note = (
            " Changes need the user's approval."
            if any(
                tool.tier == OUTSIDE
                for tool in found.tools
                if tool_available(tool, mcp_names)
            )
            else ""
        )
        lines.append(f"- `{found.name}`: {found.description}{note}")
    return "\n".join(lines)


def not_available_list() -> str:
    return "; ".join(NOT_AVAILABLE)


def registry_problems() -> list[str]:
    """Consistency rules enforced in CI: every tool has a tier, and every pack
    and specialist has eval cases."""
    problems = []
    seen: dict[str, str] = {}
    for group in PACKS:
        if not group.evals:
            problems.append(f"Pack {group.name} has no eval cases")
        if not group.description.strip():
            problems.append(f"Pack {group.name} has no description")
        for tool in group.tools:
            if tool.name in seen:
                problems.append(
                    f"Tool {tool.name} is in both {seen[tool.name]} and {group.name}"
                )
            seen[tool.name] = group.name
            if tool.tier not in TIER_LABELS:
                problems.append(f"Tool {tool.name} has no valid tier")
            if tool.tier != READ and tool.parallel:
                problems.append(f"Write tool {tool.name} cannot run in parallel")
            if tool.agent_scoped and tool.source != "mcp":
                problems.append(f"Only MCP tools can be agent scoped: {tool.name}")
    if not SPECIALISTS or SPECIALISTS[0].name != ASSISTANT:
        problems.append("The assistant must be the first specialist")
    owned: dict[str, str] = {}
    for item in SPECIALISTS:
        if not item.evals:
            problems.append(f"Specialist {item.name} has no eval cases")
        if not item.job.strip():
            problems.append(f"Specialist {item.name} has no job description")
        if item.name != ASSISTANT and not item.progress:
            problems.append(f"Specialist {item.name} has no progress line")
        for name in (*item.packs, *item.toolkits):
            found = pack(name)
            if found is None:
                problems.append(f"Specialist {item.name} names unknown pack {name}")
            elif found.shared or name == _LOADER:
                problems.append(f"Specialist {item.name} lists shared pack {name}")
        for name in item.packs:
            if name in owned:
                problems.append(
                    f"Pack {name} is the job of both {owned[name]} and {item.name}"
                )
            owned[name] = item.name
        for name in item.toolkits:
            if (found := pack(name)) is not None and not found.howto(item.name):
                problems.append(f"Toolkit {name} has no how-to text")
    for group in PACKS:
        if not group.shared and group.name != _LOADER and group.name not in owned:
            problems.append(f"Pack {group.name} is no specialist's job")
    return problems
