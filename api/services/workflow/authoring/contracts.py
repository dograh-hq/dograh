"""Business handoffs shared by the builder runtime and external MCP hosts."""

import json
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class AuthoringStage(str, Enum):
    build_requirements = "build_requirements"
    build = "build"
    review = "review"


class Handoff(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CallBrief(Handoff):
    goal: Text = Field(
        description="One sentence: what a successful call achieves and for whom."
    )
    direction: Literal["inbound", "outbound", "both"] = Field(
        description="Whether the agent receives calls, places them, or both."
    )
    information_to_collect: list[Text] = Field(
        default_factory=list,
        description=(
            "Each fact the agent must capture from the caller, in the customer's "
            "words, for example 'preferred appointment date'."
        ),
    )
    business_rules: list[Text] = Field(
        default_factory=list,
        description=(
            "Policies only the customer can supply: eligibility, hours, what to do "
            "on refusal, wrong person, or out-of-scope requests. "
            "State any required data lookup or update here as what "
            "happens and when."
        ),
    )
    success_criteria: list[Text] = Field(
        min_length=1,
        description="Observable outcomes that mark the call as successful.",
    )
    assumptions: list[Text] = Field(
        default_factory=list,
        description=(
            "Optional or deferred details resolved with a sensible default, stated "
            "so the customer can correct them."
        ),
    )
    built_now: list[Text] = Field(
        default_factory=list,
        description=(
            "Requested actions the first draft performs with no setup, for "
            "example 'collects the caller's preferred time'."
        ),
    )
    needs_setup: list[Text] = Field(
        default_factory=list,
        description=(
            "Requested actions that are possible but need a connection, "
            "credential, number or setting first. Say what is needed, for example "
            "'booking the slot: needs your booking system's API endpoint'."
        ),
    )
    not_supported: list[Text] = Field(
        default_factory=list,
        description=(
            "Requested actions the platform cannot do today, each with the "
            "closest alternative, for example 'sending an SMS confirmation: not "
            "available; a webhook after the call can trigger it in your system'."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_brief(cls, value):
        # Preserve requirements from the original approval-checkpoint schema
        # as business context, while continuing to reject unknown new fields.
        if isinstance(value, dict):
            value = dict(value)
            value.pop("open_questions", None)
            rules = list(value.get("business_rules", []))
            for field in (
                "audience",
                "trigger",
                "information_available_at_start",
                "conversation_steps",
                "data_operations",
                "exit_conditions",
                "acceptance_scenarios",
            ):
                item = value.pop(field, None)
                if item:
                    text = item if isinstance(item, str) else json.dumps(item)
                    rules.append(f"{field.replace('_', ' ')}: {text}")
            value["business_rules"] = rules
        return value


class BuildResult(Handoff):
    code: Text
    summary: Text
    configuration_gaps: list[Text] = Field(default_factory=list)


class ReviewResult(Handoff):
    verdict: Literal["ready", "revise", "needs_input"]
    summary: Text
    blocking_findings: list[Text] = Field(default_factory=list)
    advisories: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_verdict(self):
        if (self.verdict == "ready") == bool(self.blocking_findings):
            raise ValueError(
                "Ready requires no blockers; other verdicts require findings"
            )
        return self
