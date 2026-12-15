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


def test_jinja_the_renderer_supports_is_clean():
    errors, warnings = lint_workflow(
        workflow(
            greeting=(
                "{% if first_name %}Hi {{first_name}}{% else %}Hi there{% endif %}, "
                "thanks for calling."
            ),
            prompt=(
                "{% if visits > 3 and not blocked %}A regular.{% elif vip == true %}"
                "A VIP.{% else %}A new caller.{% endif %} Name: {{ a or b }}."
            ),
            speech="Goodbye {{first_name | default('friend')}}.",
        )
    )
    assert errors == [] and warnings == []


@pytest.mark.parametrize(
    "text,reason",
    [
        ("{% for item in items %}{{item}}{% endfor %}", "For is not permitted"),
        ("Hello {{ first_name | capitalize() }}.", "Unsupported prompt filter"),
        ("The total is {{ amount + 1 }}.", "Add is not permitted"),
        ("Hello {{ first name }}.", "expected token"),
        ("{% if vip %}Welcome back.", "Unexpected end of template"),
        ("Hello {{first_name.", "expected name or number"),
    ],
)
def test_a_template_the_renderer_cannot_render_is_an_error_wherever_it_appears(
    text, reason
):
    for field, payload in (
        ("greeting", workflow(greeting=text)),
        ("prompt", workflow(prompt=text)),
    ):
        errors, _ = lint_workflow(payload)
        assert len(errors) == 1
        error = errors[0]
        assert error["kind"] == "node" and error["id"] == "1"
        assert error["field"] == field
        message = error["message"]
        assert message.startswith(f'{field} of node "Welcome": ')
        # The message gives the renderer's reason, what a caller would hear
        # and what can be written instead.
        assert reason in message
        assert "would be read out as written" in message
        assert "`{{variable | default('fallback text')}}`" in message
    errors, _ = lint_workflow(workflow(speech=text))
    assert errors[0]["kind"] == "edge" and errors[0]["field"] == "transition_speech"


def test_what_lint_calls_an_error_is_what_a_caller_would_hear():
    text = "Hello {{ first_name | capitalize() }}."
    errors, _ = lint_workflow(workflow(greeting=text))
    assert errors
    assert render_spoken(workflow(greeting=text))[0]["with_values_missing"] == (
        "Hello capitalize()."
    )


def test_odd_but_working_fallbacks_are_warnings_not_errors():
    errors, warnings = lint_workflow(
        workflow(
            prompt=(
                'Greet {{first_name | "friend"}}, {{title | default}} '
                "and {{city | upper}}."
            )
        )
    )
    assert errors == []
    quoted, bare, case = messages(warnings)
    assert "quotes become part of the text" in quoted
    assert "`{{first_name | friend}}`" in quoted
    assert "would say the word “default”" in bare
    # A filter needs parentheses when the placeholder stands alone.
    assert "would say the word “upper”" in case
    assert "`{{city | upper()}}`" in case

    # The older colon form: quotes after it are spoken too, and with nothing
    # after `fallback` the renderer says the variable's own name.
    text = 'Hi {{first_name | fallback:"there"}} from {{city | fallback}}.'
    errors, warnings = lint_workflow(workflow(prompt=text))
    assert errors == []
    quoted, named = messages(warnings)
    assert "quotes become part of the text" in quoted
    assert "`{{first_name | there}}`" in quoted
    assert "would say “City”" in named
    assert render_spoken(workflow(greeting=text))[0]["with_values_missing"] == (
        'Hi "there" from City.'
    )


def test_a_filter_name_is_a_filter_once_the_text_is_jinja():
    # Beside a block the same text goes through Jinja, where `default` is the
    # filter and not the word.
    text = "{% if vip %}Welcome back. {% endif %}Hi {{first_name | default}}."
    errors, warnings = lint_workflow(workflow(prompt=text))
    assert errors == [] and warnings == []
    assert render_spoken(workflow(greeting=text))[0]["with_values_missing"] == "Hi ."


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
    # A filter that only changes the case supplies no fallback.
    _, warnings = lint_workflow(workflow(greeting="Hi {{first_name | upper()}}."))
    assert "has no fallback" in warnings[0]["message"]
    # A condition around the value is the fallback.
    _, warnings = lint_workflow(
        workflow(greeting="{% if first_name %}Hi {{first_name}}.{% endif %} Hello.")
    )
    assert warnings == []
    # A condition on something else is not, and neither is a block elsewhere.
    for greeting in (
        "{% if vip %}Welcome back, {{first_name}}.{% endif %} Hello.",
        "{% if vip %}Welcome back. {% endif %}Hi {{first_name}}, it is {{city}}.",
    ):
        _, warnings = lint_workflow(workflow(greeting=greeting))
        assert warnings and all(
            "has no fallback" in message for message in messages(warnings)
        )
        assert "`{{first_name}}`" in warnings[0]["message"]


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
            speech="Goodbye {{first_name | 'friend'}}.",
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
            "with_values_missing": "Goodbye 'friend'.",
        },
    ]
    # A condition gets a value for the name it tests.
    assert render_spoken(
        workflow(
            greeting="{% if first_name %}Hi {{first_name}}{% else %}Hi there{% endif %}."
        )
    ) == [
        {
            "where": 'greeting of node "Welcome"',
            "with_sample_values": "Hi [first_name].",
            "with_values_missing": "Hi there.",
        }
    ]
    # The nonnumeric sample "[visits]" takes the same branch as a missing value.
    assert render_spoken(
        workflow(
            greeting="{% if visits > 3 %}Welcome back.{% else %}Welcome.{% endif %}"
        )
    ) == [
        {
            "where": 'greeting of node "Welcome"',
            "with_sample_values": "Welcome.",
            "with_values_missing": "Welcome.",
        }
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
async def test_the_previewer_rejects_what_cannot_render_and_renders_both_fallback_forms():
    with patch(
        "api.services.workflow.builder_validation.validate_workflow_tool_name_collisions",
        new=AsyncMock(return_value=[]),
    ):
        wrong = await preview_workflow_code(
            SOURCE.format(greeting="Hi {{first_name | capitalize()}}!"), 7
        )
        results = [
            await preview_workflow_code(SOURCE.format(greeting=greeting), 7)
            for greeting in (
                "Hi {{first_name | there}}!",
                "Hi {{first_name | default('there')}}!",
            )
        ]
    assert wrong["valid"] is False
    assert "workflow" not in wrong
    assert "would be read out as written" in wrong["errors"][0]["message"]
    for right in results:
        assert right["valid"] is True and right["warnings"] == []
        assert right["rendered"] == [
            {
                "where": 'greeting of node "Welcome"',
                "with_sample_values": "Hi [first_name]!",
                "with_values_missing": "Hi there!",
            }
        ]
