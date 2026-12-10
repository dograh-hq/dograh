"""Lint rules catch templates a live call would speak aloud as written."""

from unittest.mock import AsyncMock, patch

import pytest

from api.services.workflow.builder_validation import preview_workflow_code
from api.services.workflow.lint import lint_workflow, render_spoken


def workflow(greeting="Hello.", prompt="Help the caller.", speech=None, **start):
    return {
        "nodes": [
            {
                "id": "1",
                "type": "startCall",
                "data": {
                    "name": "Welcome",
                    "greeting": greeting,
                    "prompt": prompt,
                    **start,
                },
            },
            {
                "id": "2",
                "type": "endCall",
                "data": {"name": "Goodbye", "prompt": "Bye."},
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "1",
                "target": "2",
                "data": {
                    "label": "Done",
                    "condition": "The caller is finished",
                    **({"transition_speech": speech} if speech else {}),
                },
            }
        ],
    }


def messages(issues):
    return [issue["message"] for issue in issues]


def test_jinja_fallback_is_an_error_that_shows_the_corrected_form():
    errors, _ = lint_workflow(
        workflow("Hi {{first_name | default('there')}}, thanks for calling.")
    )
    assert len(errors) == 1
    error = errors[0]
    assert error["kind"] == "node" and error["id"] == "1"
    assert error["field"] == "greeting"
    assert 'greeting of node "Welcome"' in error["message"]
    # The message says what would be spoken and what to write instead.
    assert "would say “default('there')”" in error["message"]
    assert "`{{first_name | there}}`" in error["message"]
    # A filter with no literal has nothing to keep.
    errors, _ = lint_workflow(workflow("Hi {{first_name | upper()}}."))
    assert "`{{first_name}}`" in errors[0]["message"]


@pytest.mark.parametrize(
    "text,fragment",
    [
        ("{% if vip %}Welcome back.{% endif %}", "Jinja block"),
        ("Hello {{ first_name or 'friend' }}.", "not a supported placeholder"),
        ("Hello {{first_name.", "never closed"),
    ],
)
def test_unsupported_template_syntax_is_an_error_wherever_it_appears(text, fragment):
    for payload in (workflow(greeting=text), workflow(prompt=text)):
        errors, _ = lint_workflow(payload)
        assert errors and all(fragment in message for message in messages(errors))
    errors, _ = lint_workflow(workflow(speech=text))
    assert errors[0]["kind"] == "edge" and errors[0]["field"] == "transition_speech"


def test_odd_but_working_fallbacks_are_warnings_not_errors():
    errors, warnings = lint_workflow(
        workflow(prompt='Greet {{first_name | "friend"}} and {{title | default}}.')
    )
    assert errors == []
    quoted, bare = messages(warnings)
    assert "quotes become part of the text" in quoted
    assert "`{{first_name | friend}}`" in quoted
    assert "would say the word “default”" in bare


def test_spoken_text_needs_a_fallback_but_a_prompt_does_not():
    _, warnings = lint_workflow(
        workflow(
            greeting="Hi {{first_name}}, this is Maya.",
            prompt="The caller is {{first_name}} from {{initial_context.company}}.",
            speech="One moment, {{first_name}}.",
        )
    )
    assert [(w["kind"], w["field"]) for w in warnings] == [
        ("node", "greeting"),
        ("edge", "transition_speech"),
    ]
    assert all("has no fallback" in message for message in messages(warnings))
    assert "`{{first_name | words to say instead}}`" in warnings[0]["message"]


def test_supported_forms_are_clean():
    errors, warnings = lint_workflow(
        workflow(
            greeting=(
                "Hi {{first_name | there}}, it is {{current_weekday}} "
                "{{current_time_Asia/Kolkata}}. {{title | fallback:Customer}}"
            ),
            prompt="Order {{initial_context.order.id | unknown}} for {{first_name}}.",
            speech="Thanks {{first_name | there}}!",
        )
    )
    assert errors == [] and warnings == []


def test_audio_greetings_are_not_checked_as_spoken_text():
    _, warnings = lint_workflow(
        workflow(greeting="Hi {{first_name}}", greeting_type="audio")
    )
    assert warnings == []
    assert (
        render_spoken(workflow(greeting="Hi {{first_name}}", greeting_type="audio"))
        == []
    )


def test_a_step_no_path_reaches_is_reported():
    payload = workflow()
    payload["nodes"].append(
        {"id": "3", "type": "agentNode", "data": {"name": "Orphan", "prompt": "x"}}
    )
    # Shared instructions are never connected by edges, so they are not steps.
    payload["nodes"].append(
        {"id": "4", "type": "globalNode", "data": {"name": "Persona", "prompt": "x"}}
    )
    errors, warnings = lint_workflow(payload)
    assert errors == []
    assert messages(warnings) == [
        'Step "Orphan" cannot be reached from the start of the call. Connect it '
        "with an edge or remove it."
    ]


def test_rendered_preview_shows_what_a_caller_hears_with_and_without_values():
    rendered = render_spoken(
        workflow(
            greeting="Hi {{first_name | there}}, about order {{initial_context.order.id}}.",
            speech="Goodbye {{first_name | default('friend')}}.",
        )
    )
    assert rendered == [
        {
            "where": 'greeting of node "Welcome"',
            "with_sample_values": "Hi [first_name], about order [id].",
            "with_values_missing": "Hi there, about order .",
        },
        {
            "where": 'transition_speech of edge "Done"',
            "with_sample_values": "Goodbye [first_name].",
            # The mistake is audible exactly where a value is missing.
            "with_values_missing": "Goodbye default('friend').",
        },
    ]
    # Text without placeholders is shown once.
    assert render_spoken(workflow(greeting="Hello.")) == [
        {"where": 'greeting of node "Welcome"', "with_sample_values": "Hello."}
    ]


SOURCE = """import {{ Workflow }} from "@dograh/sdk";
import {{ startCall, endCall }} from "@dograh/sdk/typed";
const wf = new Workflow({{ name: "Receptionist" }});
const start = wf.addTyped(startCall({{ name: "Welcome", greeting: "{greeting}", prompt: "Greet the caller." }}));
const end = wf.addTyped(endCall({{ name: "Goodbye", prompt: "Say goodbye." }}));
wf.edge(start, end, {{ label: "Done", condition: "The caller is finished" }});"""


@pytest.mark.asyncio
async def test_the_previewer_rejects_the_jinja_fallback_and_renders_the_right_one():
    with patch(
        "api.services.workflow.builder_validation.validate_workflow_tool_name_collisions",
        new=AsyncMock(return_value=[]),
    ):
        wrong = await preview_workflow_code(
            SOURCE.format(greeting="Hi {{first_name | default('there')}}!"), 7
        )
        right = await preview_workflow_code(
            SOURCE.format(greeting="Hi {{first_name | there}}!"), 7
        )
    assert wrong["valid"] is False
    assert "workflow" not in wrong
    assert "`{{first_name | there}}`" in wrong["errors"][0]["message"]
    assert right["valid"] is True and right["warnings"] == []
    assert right["rendered"] == [
        {
            "where": 'greeting of node "Welcome"',
            "with_sample_values": "Hi [first_name]!",
            "with_values_missing": "Hi there!",
        }
    ]
