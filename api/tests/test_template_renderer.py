from api.services.workflow.workflow_graph import extract_template_variables
from api.utils.template_renderer import render_template


def test_initial_context_prefix_resolves_against_flat_context():
    context = {
        "first_name": "Abhishek",
        "runtime_configuration": {
            "realtime_model": "gpt-realtime-2",
        },
    }

    assert (
        render_template("Hi {{initial_context.first_name | there}}", context)
        == "Hi Abhishek"
    )
    assert (
        render_template(
            "Model {{initial_context.runtime_configuration.realtime_model}}", context
        )
        == "Model gpt-realtime-2"
    )


def test_initial_context_prefix_prefers_explicit_initial_context():
    context = {
        "first_name": "Flat",
        "initial_context": {
            "first_name": "Nested",
        },
    }

    assert render_template("Hi {{initial_context.first_name}}", context) == "Hi Nested"


def test_initial_context_prefix_uses_fallback_when_missing_from_both_contexts():
    assert (
        render_template("Hi {{initial_context.first_name | there}}", {}) == "Hi there"
    )


def test_clock_variables_are_not_asked_of_source_data():
    """A campaign's contact file cannot supply what the clock supplies.

    ``{{current_time_<TZ>}}`` is resolved here at render time, so a workflow
    using one is complete without a column named after it. Treating it as a
    required variable rejected contact files that had everything they could
    have.
    """
    required = extract_template_variables(
        "Hi {{customer_name}}, it is {{current_time_America/New_York}} "
        "on {{current_weekday_America/New_York}}. {{current_time}} "
        "{{current_weekday}}"
    )

    assert required == {"customer_name"}


def test_clock_variables_still_render():
    rendered = render_template("It is {{current_weekday_America/New_York}}", {})

    assert rendered != "It is "
    assert "{{" not in rendered


def test_template_renderer_runtime_error_falls_back_gracefully():
    """Verify that runtime errors (like TypeError on arithmetic with None) do not crash live calls."""
    context = {"amount": None, "greeting": "Hello"}
    template = "{# dograh:jinja #}Greeting: {{ greeting }}. Math: {{ amount + 1 }}"
    rendered = render_template(template, context)
    assert "Greeting: Hello" in rendered


def test_template_renderer_security_error_blocks_exploit():
    """Verify that SecurityError does not fall back to legacy regex and returns empty string."""
    template = "{# dograh:jinja #}{{ [].__class__.__mro__ }}"
    rendered = render_template(template, {})
    assert rendered == ""


def test_extract_template_variables_excludes_jinja_locals():
    """Verify that loop targets and set variables are excluded from campaign required variables."""
    # Loop over range has no source data requirements
    assert (
        extract_template_variables(
            "{# dograh:jinja #}{% for i in range(3) %}{{ i }}{% endfor %}"
        )
        == set()
    )

    # Local set assignment is not required from contact CSV
    assert (
        extract_template_variables("{# dograh:jinja #}{% set x = 123 %}{{ x }}")
        == set()
    )

    # Loop with parenthesized and unparenthesized tuple unpack targets
    assert extract_template_variables(
        "{# dograh:jinja #}{% for (k, v) in pairs %}{{ k }}: {{ v }}{% endfor %}"
    ) == {"pairs"}
    assert extract_template_variables(
        "{# dograh:jinja #}{% for k, v in pairs %}{{ k }}: {{ v }}{% endfor %}"
    ) == {"pairs"}

    # Loop target is local, but iterable is required
    assert extract_template_variables(
        "{# dograh:jinja #}{% for item in items %}{{ item }}{% endfor %}"
    ) == {"items"}

    # Conditions require their test variables
    assert extract_template_variables(
        "{# dograh:jinja #}{% if is_vip %}VIP{% else %}Standard{% endif %}"
    ) == {"is_vip"}

    # Variables with fallback/default are optional
    assert (
        extract_template_variables("{# dograh:jinja #}Hi {{ name | default('there') }}")
        == set()
    )
    assert (
        extract_template_variables(
            "{# dograh:jinja #}Hi {{ name | fallback('there') }}"
        )
        == set()
    )

    # Variable used bare without fallback is required even if elsewhere used with fallback
    assert extract_template_variables(
        "{# dograh:jinja #}Hi {{ name | default('there') }}. Your name is {{ name }}."
    ) == {"name"}

    # Nested attributes are runtime-resolved and skipped
    assert (
        extract_template_variables(
            "{# dograh:jinja #}{{ user.address }} {{ gathered_context.city }}"
        )
        == set()
    )

    # Chained filters with default/fallback are optional
    assert (
        extract_template_variables(
            "{# dograh:jinja #}{{ name | upper | default('there') }}"
        )
        == set()
    )
    assert (
        extract_template_variables(
            "{# dograh:jinja #}{{ name | trim | lower | default('there') }}"
        )
        == set()
    )

    # Loop-local reference shadowing external defaulted name does not leak into required variables
    assert extract_template_variables(
        "{# dograh:jinja #}{% for name in names %}{{ name }}{% endfor %}Hi {{ name | default('there') }}"
    ) == {"names"}

    # Legacy hyphenated variables are preserved as required contact fields without prose or quoted-string collisions
    assert extract_template_variables(
        "{# dograh:jinja #}Hello {{ customer-name }}"
    ) == {"customer-name"}
    assert extract_template_variables(
        "{# dograh:jinja #}Hello {{ customer }} and {{ customer-name }}"
    ) == {"customer", "customer-name"}
    assert extract_template_variables(
        "{# dograh:jinja #}{{ name }}: {{ 'follow-up' }}"
    ) == {"name"}
    assert extract_template_variables(
        "{# dograh:jinja #}Your customer: {{ customer-name }}"
    ) == {"customer-name"}


def test_runtime_supplied_variables_are_not_asked_of_source_data():
    """Campaign dispatch sets these in every call's context, so a contact
    file never needs columns for them."""
    required = extract_template_variables(
        "Hi {{customer_name}}, calling {{called_number}} from {{caller_number}} "
        "for campaign {{campaign_id}} via {{provider}} ({{source_uuid}}), "
        "run {{workflow_run_id}}"
    )

    assert required == {"customer_name"}


def test_jinja_is_opt_in_for_ambiguous_filter_names():
    prompt = "Hello {{ name | title }}"
    assert render_template(prompt, {}) == "Hello title"
    assert render_template(prompt, {"name": "sam lee"}) == "Hello sam lee"
    assert (
        render_template("{# dograh:jinja #}" + prompt, {"name": "sam lee"})
        == "Hello Sam Lee"
    )
    assert extract_template_variables(prompt) == set()


def test_hyphenated_keys_in_jinja_expressions():
    prompt = "{# dograh:jinja #}{{ crm.order-total * 2 }} {{ customer-name + '!' }}"
    assert (
        render_template(prompt, {"crm": {"order-total": 12}, "customer-name": "Sam"})
        == "24 Sam!"
    )
    assert extract_template_variables(prompt) == {"customer-name"}


def test_unmarked_greeting_selects_one_branch():
    greeting = (
        "{% if first_name == 'Abhishek' %}Hey there {{first_name}}."
        "{% elif first_name == 'Deepa' %}Hi {{first_name}}."
        "{% else %}Hey {{first_name | default('there')}}!{% endif %}"
    )
    assert (
        render_template(greeting, {"first_name": "Abhishek"}) == "Hey there Abhishek."
    )
    assert render_template(greeting, {"first_name": "Deepa"}) == "Hi Deepa."
    assert render_template(greeting, {}) == "Hey there!"
    assert render_template("{{ name | title() }}", {"name": "sam lee"}) == "Sam Lee"


def test_jinja_preserves_nested_field_identity_and_clock_literals():
    value = "{{ crm.customer-name }} / {{ crm.customer__hyphen__name }} / {{ 'current_time_America/New_York' }}. In prose: current_time_America/New_York"
    assert (
        render_template(
            value, {"crm": {"customer-name": "Alice", "customer__hyphen__name": "Bob"}}
        )
        == "Alice / Bob / current_time_America/New_York. In prose: current_time_America/New_York"
    )


def test_legacy_punctuation_and_literal_caller_data():
    from api.services.workflow.jinja_validation import validate_workflow_jinja_templates

    prompt = "Hi {{ name | there! }}"
    assert (
        validate_workflow_jinja_templates(
            {"nodes": [{"id": "1", "data": {"prompt": prompt}}]}
        )
        == []
    )
    assert render_template(prompt, {}) == "Hi there!"
    greeting = "{% if name %}Hi {{ name }}{% else %}Welcome{% endif %}"
    for ctx in [{}, {"name": ""}]:
        assert render_template(greeting, ctx) == "Welcome"
    assert (
        render_template(greeting, {"name": "{{ order_id }}", "order_id": "dummy"})
        == "Hi {{ order_id }}"
    )


def test_jinja_uses_replay_clock():
    from datetime import UTC, datetime

    from api.utils.template_renderer import template_clock

    with template_clock(datetime(2000, 1, 1, 12, tzinfo=UTC)):
        assert (
            render_template(
                "{% if true %}{{ current_weekday }} {{ current_time_UTC }}{% endif %}",
                {},
            )
            == "Saturday 2000-01-01 12:00:00 UTC"
        )


def test_jinja_source_limit_is_enforced_before_render_or_save():
    from api.utils.jinja_engine import MAX_TEMPLATE_CHARS, validate_jinja_syntax

    prompt = "{% if true %}" + "a" * MAX_TEMPLATE_CHARS + "{% endif %}"
    assert not validate_jinja_syntax(prompt)[0]
    assert render_template(prompt, {}) == ""


def test_jinja_worker_timeout_fails_closed(monkeypatch):
    import subprocess

    from api.utils import jinja_worker

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("renderer", kwargs["timeout"])

    monkeypatch.setattr(jinja_worker.subprocess, "run", timeout)
    assert render_template("{% if name %}hello{% endif %}", {"name": "Sam"}) == ""


def test_each_render_uses_only_its_call_context():
    prompt = "{% if account %}{{ account }}{% else %}none{% endif %}"
    assert render_template(prompt, {"account": "sample-A"}) == "sample-A"
    assert render_template(prompt, {}) == "none"


def test_long_legacy_prompt_keeps_surrounding_text():
    prefix = "x" * 70000
    assert render_template(prefix + "{{ name }}", {"name": "Ada"}) == prefix + "Ada"


def test_campaign_dependencies_include_filter_keywords_and_respect_block_scope():
    assert extract_template_variables(
        "{{ value | round(precision=digits) | default(0) }}"
    ) == {"digits"}
    template = (
        "{% with temporary=source %}{% set label %}{{ temporary }} {{ suffix }}"
        "{% endset %}{{ label }}{% endwith %}{{ temporary }}"
    )
    assert extract_template_variables(template) == {"source", "suffix", "temporary"}


def test_oversize_unused_crm_data_does_not_blank_a_prompt():
    initial = {"first_name": "Ada", "notes": "x" * 300000}
    template = "{% if first_name %}Hello {{ initial_context.first_name }}{% endif %}"
    for context in (initial, {"initial_context": initial}):
        assert render_template(template, context) == "Hello Ada"
    assert render_template("{% if true %}{{ notes }}{% endif %}", initial) == ""


def test_oversize_context_ignores_shadowed_operands_and_jinja_locals():
    huge = "x" * 300000
    template = "{% set local = 7 %}{% for row in rows %}{{ row }}{% endfor %} {{ local }} {{ full-name }}"
    assert (
        render_template(
            template,
            {
                "rows": ["A"],
                "row": huge,
                "local": huge,
                "full-name": "Ada",
                "full": huge,
            },
        )
        == "A 7 Ada"
    )
    assert (
        render_template(
            "{% if true %}{{ total-fee }}{% endif %}",
            {"total": 7, "fee": 2, "notes": huge},
        )
        == "5"
    )


def test_oversize_lookup_error_keeps_worker_exception(monkeypatch):
    import pytest

    from api.utils import jinja_worker

    def invalid(_request):
        raise ValueError("Unable to render this Jinja expression.")

    monkeypatch.setattr(jinja_worker, "_run_worker", invalid)
    with pytest.raises(ValueError, match="Unable to render"):
        jinja_worker.render_isolated(
            "{{ items[0] }}", {"notes": "x" * 300000}, replace_escaped_newlines=True
        )


def test_oversize_context_local_shadow_does_not_widen_external_path():
    assert (
        render_template(
            "{{ row.label }}{% for row in rows %}{{ row.notes }}{% endfor %}",
            {"row": {"label": "A", "notes": "x" * 300000}, "rows": [{"notes": "B"}]},
        )
        == "AB"
    )
