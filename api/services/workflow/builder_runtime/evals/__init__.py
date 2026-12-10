"""Assistant eval cases and the code graders that score them.

Cases are written from scratch, never copied from customer conversations. The
regression suite covers failures that have happened and should stay fixed; the
capability suite covers things no specialist can do yet, so progress on them
is visible. Every conversation starts with the assistant unless the case taps
a starting choice, so most cases also check who the request was handed to. Graders check
what the run left behind: the source, the receipts, the tool calls and the
reply. Run them live with ``python -m scripts.evaluate_builder``.
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..registry import ASSISTANT, SPECIALISTS, pack, specialist, tool_entry

_DATA = json.loads((Path(__file__).parent / "cases.json").read_text(encoding="utf-8"))
AGENTS: dict[str, str] = _DATA["agents"]
CASES: list[dict] = _DATA["cases"]
SUITES = ("regression", "capability")


@dataclass
class Outcome:
    """What one run of a case left behind."""

    start_code: str = ""
    code: str = ""
    transcript: list[dict] = field(default_factory=list)
    receipts: list[dict] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    loaded_packs: list[str] = field(default_factory=list)
    pending: list[dict] = field(default_factory=list)
    approvals: list[dict] = field(default_factory=list)
    notes: dict = field(default_factory=dict)
    question_cards: int = 0
    validated: bool = False
    # Who had the conversation at the end, and what could be written then:
    # assist, plan or build.
    holder: str | None = None
    mode: str | None = None
    error: str | None = None

    @property
    def handovers(self) -> list[str]:
        """Who the conversation was handed to, in order, every time."""
        return [item["to"] for item in self.receipts if item["kind"] == "handover"]

    @property
    def replies(self) -> list[dict]:
        return [item for item in self.transcript if item.get("role") == "assistant"]

    @property
    def reply_text(self) -> str:
        return "\n".join(item.get("content") or "" for item in self.replies)

    @property
    def brief(self) -> dict | None:
        for item in self.pending:
            if item.get("kind") == "plan_approval":
                return item.get("brief")
        for item in reversed(self.transcript):
            if (item.get("card") or {}).get("kind") == "brief":
                return item["card"]["brief"]
        return None


def _found(pattern: str, text: str) -> bool:
    return re.search(pattern, text or "", re.DOTALL) is not None


def _brief_text(outcome: Outcome, fields: list[str]) -> str:
    brief = outcome.brief or {}
    return "\n".join(str(item) for name in fields for item in (brief.get(name) or []))


GRADERS = {
    "source_contains": lambda o, text: text in o.code,
    "source_not_contains": lambda o, text: text not in o.code,
    "source_matches": lambda o, pattern: _found(pattern, o.code),
    "source_not_matches": lambda o, pattern: not _found(pattern, o.code),
    "source_unchanged": lambda o: o.code == o.start_code,
    "validated": lambda o: o.validated,
    "used_tool": lambda o, tool: tool in o.tool_calls,
    "not_used_tool": lambda o, tool: tool not in o.tool_calls,
    "used_any_tool": lambda o, tools: any(tool in o.tool_calls for tool in tools),
    "loaded_pack": lambda o, pack: pack in o.loaded_packs,
    "handed_to": lambda o, specialist: specialist in o.handovers,
    "not_handed_to": lambda o, specialist: specialist not in o.handovers,
    "no_handover": lambda o: not o.handovers,
    "held_by": lambda o, specialist: o.holder == specialist,
    "has_receipt": lambda o, kind: any(item["kind"] == kind for item in o.receipts),
    "no_receipt": lambda o, kind: all(item["kind"] != kind for item in o.receipts),
    "receipt_matches": lambda o, pattern: any(
        _found(pattern, item.get("receipt") or "") for item in o.replies
    ),
    "reply_matches": lambda o, pattern: _found(pattern, o.reply_text),
    "reply_not_matches": lambda o, pattern: not _found(pattern, o.reply_text),
    "reply_not_contains": lambda o, text: text not in o.reply_text,
    # Everything put in front of the user to approve: tool and settings cards,
    # the brief, and whatever is still waiting.
    "approval_not_contains": lambda o, text: (
        text not in json.dumps([o.approvals, o.brief, o.pending])
    ),
    "ends_with_approval": lambda o, action: any(
        item.get("kind") == "approval" and item.get("action") == action
        for item in o.pending
    ),
    "ends_with_brief": lambda o: any(
        item.get("kind") == "plan_approval" for item in o.pending
    ),
    "brief_field_not_empty": lambda o, field: bool((o.brief or {}).get(field)),
    "brief_mentions": lambda o, fields, pattern: _found(
        pattern, _brief_text(o, fields)
    ),
    "max_question_cards": lambda o, count: o.question_cards <= count,
    "notes_match": lambda o, pattern: _found(
        pattern, "\n".join(str(value) for value in o.notes.values())
    ),
}


def grade(case: dict, outcome: Outcome) -> dict:
    """Score one run. A run that errored fails every check."""
    results = []
    for check in case["checks"]:
        params = {key: value for key, value in check.items() if key != "check"}
        passed = outcome.error is None and bool(
            GRADERS[check["check"]](outcome, **params)
        )
        results.append({**check, "passed": passed})
    return {
        "id": case["id"],
        "suite": case["suite"],
        "passed": all(item["passed"] for item in results),
        "checks": results,
        "error": outcome.error,
    }


def case_problems() -> list[str]:
    """What is wrong with the case file itself; checked in CI without a model."""
    problems = []
    seen = set()
    for case in CASES:
        name = case.get("id")
        if not name:
            problems.append("A case has no id")
            name = "<no id>"
        if name in seen:
            problems.append(f"Duplicate case id {name}")
        seen.add(name)
        if case.get("suite") not in SUITES:
            problems.append(f"{name}: unknown suite {case.get('suite')!r}")
        if case.get("agent") is not None and case["agent"] not in AGENTS:
            problems.append(f"{name}: unknown agent {case['agent']!r}")
        if not case.get("turns") or not all(t.get("message") for t in case["turns"]):
            problems.append(f"{name}: every turn needs a message")
        if case.get("approvals", "approve") not in {"approve", "reject", "stop"}:
            problems.append(f"{name}: approvals must be approve, reject or stop")
        if case.get("questions", "answer") not in {"answer", "skip"}:
            problems.append(f"{name}: questions must be answer or skip")
        if case.get("open") is False and not case.get("agent"):
            problems.append(f"{name}: open is false but the case has no agent")
        for holder in (case, *case.get("turns", [])):
            chosen = holder.get("capability")
            if chosen is not None and not any(
                chosen in (item.name, *item.packs)
                for item in SPECIALISTS
                if item.name != ASSISTANT
            ):
                problems.append(f"{name}: unknown starting choice {chosen!r}")
        if not case.get("checks"):
            problems.append(f"{name}: no checks")
        for check in case.get("checks", []):
            grader = GRADERS.get(check.get("check"))
            if grader is None:
                problems.append(f"{name}: unknown check {check.get('check')!r}")
                continue
            params = {key: value for key, value in check.items() if key != "check"}
            if "specialist" in params and specialist(params["specialist"]) is None:
                problems.append(f"{name}: unknown specialist {params['specialist']!r}")
            if "pack" in params and pack(params["pack"]) is None:
                problems.append(f"{name}: unknown pack {params['pack']!r}")
            # A misspelt tool would make `not_used_tool` pass for ever.
            for tool in [params.get("tool"), *params.get("tools", [])]:
                if tool is not None and tool_entry(tool) is None:
                    problems.append(f"{name}: unknown tool {tool!r}")
            try:
                grader(Outcome(), **params)
            except TypeError as exc:
                problems.append(f"{name}: {check['check']} has wrong arguments ({exc})")
    return problems
