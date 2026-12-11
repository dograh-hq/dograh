"""Context assembly: a system prompt per specialist, an opening written once, appended turns.

Each specialist has a system prompt that is the same for every conversation,
so the provider can cache it. It holds that specialist's job and nothing about
the others' work: the assistant's says nothing about how to build an agent, and
only the builder's holds the build instructions and the SDK reference. The
rules all of them follow, and the list of who does what, are written once and
included in each. Everything specific to a conversation goes in the opening
message. Later turns are appended and earlier messages are never rewritten.
"""

import json
import re
from functools import lru_cache
from pathlib import Path
from xml.sax.saxutils import escape

from api.services.workflow.authoring.sdk_reference import core_sdk_reference

from .registry import (
    ASSISTANT,
    not_available_list,
    pack,
    specialist_index,
    toolkit_index,
)
from .working_copy import source_revision

_ASSETS = Path(__file__).parent / "assets"
_AUTHORING = Path(__file__).parents[1] / "authoring"
_TOOLKIT = re.compile(r"\[\[TOOLKIT:([a-z_]+)\]\]")

INLINE_SOURCE_CHARACTERS = 20_000
NOTES_CHARACTERS = 2_000
NOTE_SECTIONS = {
    "purpose": "Purpose and business",
    "decisions": "Decisions and constraints the user stated",
    "findings": "Findings from tests and calls",
}


def _fill(text: str, replacements: dict) -> str:
    for marker, value in replacements.items():
        if marker in text:
            text = text.replace(marker, value())
    return text


def _asset(name: str) -> str:
    return (_ASSETS / name).read_text(encoding="utf-8").strip()


@lru_cache(maxsize=32)
def _system_prompt(holder: str, mcp_names: frozenset[str]) -> str:
    # The specialist's own text first, then the parts all of them share. A
    # shared part is filled after it is placed, so its own markers are filled
    # too.
    text = _fill(
        _asset(f"specialists/{holder}.md"),
        {
            "[[CONVERSATION_START]]": lambda: _asset("shared_start.md"),
            "[[SHARED_RULES]]": lambda: _asset("shared_rules.md"),
        },
    )
    toolkits = toolkit_index(holder, mcp_names)
    text = _fill(
        text,
        {
            # Only a specialist that has toolkits is told about them.
            "[[TOOLKITS]]": lambda: _asset("shared_toolkits.md") if toolkits else "",
        },
    )
    # A specialist whose job a pack is reads its instructions here, always.
    text = _TOOLKIT.sub(lambda match: pack(match.group(1)).howto(), text)
    text = _fill(
        text,
        {
            "[[SHARED_BOUNDARIES]]": lambda: (
                (_AUTHORING / "common.md").read_text(encoding="utf-8").strip()
            ),
            "[[SDK_SOURCE]]": lambda: (
                (_AUTHORING / "source.md").read_text(encoding="utf-8").strip()
            ),
            "[[SDK_REFERENCE]]": core_sdk_reference,
            "[[SPECIALIST_INDEX]]": lambda: specialist_index(holder, mcp_names),
            "[[TOOLKIT_INDEX]]": lambda: toolkits,
            "[[NOT_AVAILABLE]]": not_available_list,
        },
    )
    return re.sub(r"\n{3,}", "\n\n", text)


def system_prompt(mcp_names, holder: str = ASSISTANT) -> str:
    """One specialist's prompt. Stable for a deployment: it depends only on
    who has the conversation and which tools are installed."""
    return _system_prompt(holder, frozenset(mcp_names))


def toolkit_howto(name: str, holder: str) -> str:
    """A toolkit's instructions, as the specialist loading it reads them."""
    found = pack(name)
    return found.howto(holder) if found is not None else ""


def _tag(tag: str, body: str, **attributes) -> str:
    attrs = "".join(
        f' {key}="{escape(str(value), {chr(34): "&quot;"})}"'
        for key, value in attributes.items()
        if value is not None
    )
    # Text inside cannot close its own wrapper: a request that contains
    # `</user_request>` stays inside the block. Nothing else is rewritten, so
    # source code and pasted markup reach the model as written.
    body = re.sub(rf"(?i)</\s*{re.escape(tag)}", f"</ {tag}", body.strip())
    return f"<{tag}{attrs}>\n{body}\n</{tag}>"


def render_notes(notes: dict | None) -> str:
    lines = []
    for key, label in NOTE_SECTIONS.items():
        value = str((notes or {}).get(key) or "").strip()
        if value:
            lines.append(f"{label}:\n{value}")
    return "\n\n".join(lines)


def render_checklist(checklist: list[dict] | None) -> str:
    items = [item for item in checklist or [] if item.get("status") == "open"]
    if not items:
        return ""
    return "\n".join(
        f"- [{item.get('kind', 'other')}] {item['text']}" for item in items
    )


def render_source(code: str | None) -> str:
    if not code:
        return ""
    if len(code) > INLINE_SOURCE_CHARACTERS:
        return _tag(
            "source",
            "The source is too long to include. Read it with read_workflow, or "
            "with get_workflow if you do not have that tool.",
            revision=source_revision(code),
        )
    return _tag("source", code, revision=source_revision(code))


def opening_message(
    *,
    request: str,
    notes: dict | None = None,
    checklist: list[dict] | None = None,
    code: str | None = None,
    previous_summary: str | None = None,
    carried: bool = False,
) -> str:
    """The first message: what is known about the open agent, then the request.

    With no agent open it is the request and nothing else. An open agent is
    stated by its source, so nothing else has to say whether one is open.
    """
    parts = []
    if rendered := render_notes(notes):
        parts.append(_tag("agent_notes", rendered))
    if rendered := render_checklist(checklist):
        parts.append(_tag("setup_checklist", rendered))
    if previous_summary:
        parts.append(_tag("previous_conversation", previous_summary))
    if rendered := render_source(code):
        parts.append(rendered)
    if carried:
        parts.append(
            "This draft was carried over from an earlier conversation and was "
            "never saved as an agent. Check it with preview_workflow before you "
            "answer, so the user can test it."
        )
    parts.append(_tag("user_request", request))
    return "\n\n".join(parts)


def turn_message(
    *,
    request: str,
    changed_code: str | None = None,
    notes: dict | None = None,
    checklist: list[dict] | None = None,
) -> str:
    """A later turn carries the request and only what changed since the last one."""
    parts = []
    if notes is not None:
        parts.append(
            _tag("agent_notes", render_notes(notes) or "(empty)", updated="by the user")
        )
    if checklist is not None:
        parts.append(
            _tag(
                "setup_checklist",
                render_checklist(checklist) or "(nothing open)",
                updated="by the user",
            )
        )
    if changed_code is not None:
        parts.append(
            "The agent was changed outside this conversation. This is its current "
            "source. Earlier revisions and edits in this conversation no longer apply.\n"
            + render_source(changed_code)
        )
    parts.append(_tag("user_request", request))
    return "\n\n".join(parts)


def approved_brief_message(brief: dict, revision: int, guide: str) -> str:
    """Sent once, when planning hands over to building."""
    return "\n\n".join(
        [
            "Planning is over: the user approved these requirements, so draft "
            "edits now apply.",
            _tag("approved_brief", json.dumps(brief, indent=1), revision=revision),
            _tag("voice_prompting_guide", guide),
            "Write the agent now with write_workflow, using an empty "
            "expected_revision for the first draft.",
        ]
    )


def notes_from_brief(brief: dict) -> dict:
    """Seed durable notes from what the user approved."""
    purpose = (
        f"{brief.get('goal', '').strip()} ({brief.get('direction', 'inbound')} calls)"
    )
    decisions = [*brief.get("business_rules", [])]
    decisions += [f"Assumed: {item}" for item in brief.get("assumptions", [])]
    notes = {
        "purpose": purpose.strip(),
        "decisions": "\n".join(f"- {item}" for item in decisions),
        "findings": "",
    }
    return trim_notes(notes)


def notes_size(notes: dict | None) -> int:
    return sum(len(str((notes or {}).get(key) or "")) for key in NOTE_SECTIONS)


def trim_notes(notes: dict) -> dict:
    """Keep seeded notes inside the cap by shortening the longest section."""
    notes = {key: str(notes.get(key) or "").strip() for key in NOTE_SECTIONS}
    while notes_size(notes) > NOTES_CHARACTERS:
        longest = max(NOTE_SECTIONS, key=lambda key: len(notes[key]))
        excess = notes_size(notes) - NOTES_CHARACTERS
        kept = notes[longest][: max(0, len(notes[longest]) - excess - 1)]
        notes[longest] = kept.rsplit("\n", 1)[0] if "\n" in kept else kept
    return notes
