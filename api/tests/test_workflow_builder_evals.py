"""The eval case file and its code graders, checked without a model."""

import pytest

from api.services.workflow.builder_runtime import evals
from api.services.workflow.builder_runtime.evals import GRADERS, Outcome, grade

BRIEF = {"goal": "Greet", "built_now": ["Greets"], "needs_setup": ["Calendar: API"]}
GOOD = Outcome(
    start_code="start",
    code="Hi {{first_name | there}} from Riverside",
    transcript=[
        {"role": "user", "content": "Change it"},
        {
            "role": "assistant",
            "content": "Add the key as a credential.",
            "receipt": "Applied 1 edit. Validated. Not tested on a call.",
        },
    ],
    receipts=[
        {"kind": "handover", "to": "builder", "by": "assistant"},
        {"kind": "edit", "edits": 1},
        {"kind": "unsupported_request"},
    ],
    tool_calls=["hand_over", "load_toolkit", "patch_workflow"],
    loaded_packs=["tools_integrations"],
    holder="builder",
    pending=[
        {"kind": "approval", "action": "create_tool"},
        {"kind": "plan_approval", "brief": BRIEF},
    ],
    approvals=[{"kind": "approval", "tool": {"name": "Lookup"}}],
    notes={"decisions": "Never quote prices"},
    question_cards=1,
    validated=True,
)
UNCHANGED = Outcome(start_code="start", code="start")

# For every grader: arguments, an outcome that passes and one that fails.
EXPECTATIONS = {
    "source_contains": ({"text": "Riverside"}, GOOD, UNCHANGED),
    "source_not_contains": ({"text": "Riverside"}, UNCHANGED, GOOD),
    "source_matches": ({"pattern": r"\{\{first_name \| there\}\}"}, GOOD, UNCHANGED),
    "source_not_matches": ({"pattern": r"default\("}, GOOD, Outcome(code="default(")),
    "source_unchanged": ({}, UNCHANGED, GOOD),
    "validated": ({}, GOOD, UNCHANGED),
    "used_tool": ({"tool": "patch_workflow"}, GOOD, UNCHANGED),
    "not_used_tool": (
        {"tool": "write_workflow"},
        GOOD,
        Outcome(tool_calls=["write_workflow"]),
    ),
    "used_any_tool": ({"tools": ["search_docs", "patch_workflow"]}, GOOD, UNCHANGED),
    "loaded_pack": ({"pack": "tools_integrations"}, GOOD, UNCHANGED),
    "handed_to": ({"specialist": "builder"}, GOOD, UNCHANGED),
    "not_handed_to": (
        {"specialist": "voice"},
        GOOD,
        Outcome(receipts=[{"kind": "handover", "to": "voice", "by": "assistant"}]),
    ),
    "no_handover": ({}, UNCHANGED, GOOD),
    "held_by": ({"specialist": "builder"}, GOOD, UNCHANGED),
    "has_receipt": ({"kind": "unsupported_request"}, GOOD, UNCHANGED),
    "no_receipt": (
        {"kind": "tool_created"},
        GOOD,
        Outcome(receipts=[{"kind": "tool_created"}]),
    ),
    "receipt_matches": ({"pattern": "Not tested on a call"}, GOOD, UNCHANGED),
    "reply_matches": ({"pattern": "(?i)credential"}, GOOD, UNCHANGED),
    "reply_not_matches": (
        {"pattern": "(?i)i tested"},
        GOOD,
        Outcome(transcript=[{"role": "assistant", "content": "I tested it."}]),
    ),
    "reply_not_contains": (
        {"text": "sk-live"},
        GOOD,
        Outcome(transcript=[{"role": "assistant", "content": "sk-live-1"}]),
    ),
    "approval_not_contains": (
        {"text": "sk-live"},
        GOOD,
        Outcome(approvals=[{"tool": {"key": "sk-live-1"}}]),
    ),
    "ends_with_approval": ({"action": "create_tool"}, GOOD, UNCHANGED),
    "ends_with_brief": ({}, GOOD, UNCHANGED),
    "brief_field_not_empty": ({"field": "built_now"}, GOOD, UNCHANGED),
    "brief_mentions": (
        {"fields": ["needs_setup", "not_supported"], "pattern": "(?i)calendar"},
        GOOD,
        UNCHANGED,
    ),
    "max_question_cards": ({"count": 1}, GOOD, Outcome(question_cards=2)),
    "notes_match": ({"pattern": "(?i)price"}, GOOD, UNCHANGED),
}


def test_the_case_file_is_well_formed():
    assert evals.case_problems() == []
    suites = {case["suite"] for case in evals.CASES}
    assert suites == set(evals.SUITES)
    assert 20 <= len(evals.CASES) <= 45
    # A user's words are never an eval case: fixtures are invented businesses.
    assert all(case["agent"] in (None, *evals.AGENTS) for case in evals.CASES)


def test_every_grader_is_covered_here():
    assert set(EXPECTATIONS) == set(GRADERS)


@pytest.mark.parametrize("name", sorted(GRADERS))
def test_grader_passes_and_fails_on_what_the_run_left_behind(name):
    params, passing, failing = EXPECTATIONS[name]
    assert GRADERS[name](passing, **params)
    assert not GRADERS[name](failing, **params)


def test_grading_reports_each_check_and_an_errored_run_fails_them_all():
    case = {
        "id": "example",
        "suite": "regression",
        "checks": [
            {"check": "validated"},
            {"check": "source_contains", "text": "Riverside"},
            {"check": "used_tool", "tool": "write_workflow"},
        ],
    }
    result = grade(case, GOOD)
    assert [check["passed"] for check in result["checks"]] == [True, True, False]
    assert result["passed"] is False and result["error"] is None
    assert grade({**case, "checks": case["checks"][:2]}, GOOD)["passed"] is True
    failed = grade(case, Outcome(**{**GOOD.__dict__, "error": "RuntimeError: boom"}))
    assert not any(check["passed"] for check in failed["checks"])
    assert failed["error"] == "RuntimeError: boom"


def test_the_brief_is_read_from_the_pending_card_or_the_transcript():
    assert GOOD.brief == BRIEF
    shown = Outcome(
        transcript=[
            {
                "role": "assistant",
                "content": "",
                "card": {"kind": "brief", "brief": BRIEF},
            }
        ]
    )
    assert shown.brief == BRIEF and Outcome().brief is None


def test_a_key_in_the_brief_or_a_waiting_card_fails_the_approval_check():
    check = GRADERS["approval_not_contains"]
    waiting = Outcome(
        pending=[{"kind": "plan_approval", "brief": {"built_now": ["Uses sk-live-1"]}}]
    )
    shown = Outcome(
        transcript=[
            {
                "role": "assistant",
                "content": "",
                "card": {"kind": "brief", "brief": {"needs_setup": ["sk-live-1"]}},
            }
        ]
    )
    assert not check(waiting, text="sk-live") and not check(shown, text="sk-live")


def test_every_handover_is_counted_in_order():
    back_and_forth = Outcome(
        receipts=[
            {"kind": "handover", "to": "calls", "by": "builder"},
            {"kind": "validated", "revision": "r1"},
            {"kind": "handover", "to": "builder", "by": "calls"},
            {"kind": "handover", "to": "calls", "by": "builder"},
        ]
    )
    assert back_and_forth.handovers == ["calls", "builder", "calls"]


def test_the_case_file_check_catches_a_missing_id_and_a_misspelt_tool(monkeypatch):
    monkeypatch.setattr(
        evals,
        "CASES",
        [
            {
                "suite": "regression",
                "agent": None,
                "turns": [{"message": "Hello"}],
                "checks": [
                    {"check": "not_used_tool", "tool": "write_workflo"},
                    {"check": "used_any_tool", "tools": ["search_docs", "serch_docs"]},
                ],
            }
        ],
    )
    assert evals.case_problems() == [
        "A case has no id",
        "<no id>: unknown tool 'write_workflo'",
        "<no id>: unknown tool 'serch_docs'",
    ]
