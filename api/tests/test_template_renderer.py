from api.services.workflow.workflow_graph import extract_template_variables
from api.utils.template_renderer import (
    get_ignoring_case,
    render_body_template,
    render_template,
)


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


def test_template_renderer_security_error_blocks_exploit():
    """A template the sandbox rejects never reaches Python internals."""
    template = "{% if true %}{% endif %}{{ [].__class__.__mro__ }}"
    rendered = render_template(template, {})
    assert "<class" not in rendered
    assert "object" not in rendered


def test_extract_template_variables_excludes_jinja_locals():
    """Verify that loop targets and set variables are excluded from campaign required variables."""
    # Loop over range has no source data requirements
    assert (
        extract_template_variables(
            "{% if true %}{% endif %}{% for i in range(3) %}{{ i }}{% endfor %}"
        )
        == set()
    )

    # Local set assignment is not required from contact CSV
    assert (
        extract_template_variables("{% if true %}{% endif %}{% set x = 123 %}{{ x }}")
        == set()
    )

    # Loop with parenthesized and unparenthesized tuple unpack targets
    assert extract_template_variables(
        "{% if true %}{% endif %}{% for (k, v) in pairs %}{{ k }}: {{ v }}{% endfor %}"
    ) == {"pairs"}
    assert extract_template_variables(
        "{% if true %}{% endif %}{% for k, v in pairs %}{{ k }}: {{ v }}{% endfor %}"
    ) == {"pairs"}

    # Loop target is local, but iterable is required
    assert extract_template_variables(
        "{% if true %}{% endif %}{% for item in items %}{{ item }}{% endfor %}"
    ) == {"items"}

    # Conditions require their test variables
    assert extract_template_variables(
        "{% if true %}{% endif %}{% if is_vip %}VIP{% else %}Standard{% endif %}"
    ) == {"is_vip"}

    # Variables with fallback/default are optional
    assert (
        extract_template_variables(
            "{% if true %}{% endif %}Hi {{ name | default('there') }}"
        )
        == set()
    )
    assert (
        extract_template_variables(
            "{% if true %}{% endif %}Hi {{ name | fallback('there') }}"
        )
        == set()
    )

    # Variable used bare without fallback is required even if elsewhere used with fallback
    assert extract_template_variables(
        "{% if true %}{% endif %}Hi {{ name | default('there') }}. Your name is {{ name }}."
    ) == {"name"}

    # Nested attributes are runtime-resolved and skipped
    assert (
        extract_template_variables(
            "{% if true %}{% endif %}{{ user.address }} {{ gathered_context.city }}"
        )
        == set()
    )

    # Chained filters with default/fallback are optional
    assert (
        extract_template_variables(
            "{% if true %}{% endif %}{{ name | upper | default('there') }}"
        )
        == set()
    )
    assert (
        extract_template_variables(
            "{% if true %}{% endif %}{{ name | trim | lower | default('there') }}"
        )
        == set()
    )

    # Loop-local reference shadowing external defaulted name does not leak into required variables
    assert extract_template_variables(
        "{% if true %}{% endif %}{% for name in names %}{{ name }}{% endfor %}Hi {{ name | default('there') }}"
    ) == {"names"}

    # Legacy hyphenated variables are preserved as required contact fields without prose or quoted-string collisions
    assert extract_template_variables(
        "{% if true %}{% endif %}Hello {{ customer-name }}"
    ) == {"customer-name"}
    assert extract_template_variables(
        "{% if true %}{% endif %}Hello {{ customer }} and {{ customer-name }}"
    ) == {"customer", "customer-name"}
    assert extract_template_variables(
        "{% if true %}{% endif %}{{ name }}: {{ 'follow-up' }}"
    ) == {"name"}
    assert extract_template_variables(
        "{% if true %}{% endif %}Your customer: {{ customer-name }}"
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
        render_template("{% if true %}{% endif %}" + prompt, {"name": "sam lee"})
        == "Hello Sam Lee"
    )
    assert extract_template_variables(prompt) == set()


def test_hyphenated_keys_in_jinja_expressions():
    prompt = "{% if true %}{% endif %}{{ crm.order-total }} {{ customer-name }}!"
    assert (
        render_template(prompt, {"crm": {"order-total": 12}, "customer-name": "Sam"})
        == "12 Sam!"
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
    # Too large to evaluate as Jinja, so it renders as legacy text.
    assert render_template(prompt, {}) == prompt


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


def test_text_that_is_not_valid_jinja_keeps_its_legacy_rendering():
    """Prompts saved before Jinja support must not render blank."""
    context = {"name": "Ada", "items": ["a", "b"]}
    # A typo'd closing brace stays literal; the placeholders around it render.
    assert (
        render_template(
            "Reply in {{language | detected from the first message}.\nHello {{name}}.",
            context,
        )
        == "Reply in {{language | detected from the first message}.\nHello Ada."
    )
    # A legacy fallback with parentheses.
    assert (
        render_template("Hi {{name | (none)}} and {{other | (none)}}", context)
        == "Hi Ada and (none)"
    )
    # A filter the sandbox does not allow renders as it did before Jinja.
    legacy = "{{items | default([]) | tojson}}"
    assert render_template({"v": legacy}, context) == {"v": '["a", "b"]'}


# Rows queued before column names were kept as written only hold lowercase keys.
OLD_ROW = {"firstname": "Asha", "phone_number": "+15550001111"}


def test_capitalised_placeholder_finds_a_lowercase_only_row():
    assert render_template("Hi {{firstName}}", OLD_ROW) == "Hi Asha"
    assert render_template("Hi {{FIRSTNAME}}", OLD_ROW) == "Hi Asha"
    assert render_template("Hi {{ firstName | fallback:friend }}", OLD_ROW) == "Hi Asha"
    assert render_template("Hi {{ firstName | friend }}", OLD_ROW) == "Hi Asha"


def test_capitalised_placeholder_keeps_its_value_type_in_a_body_template():
    body = render_body_template({"age": "{{Age}}"}, {"age": 31})

    assert body == {"age": 31}


def test_exact_spelling_wins_over_a_differently_cased_key():
    context = {"firstName": "Exact", "firstname": "Lower"}

    assert render_template("{{firstName}}", context) == "Exact"
    assert render_template("{{firstname}}", context) == "Lower"
    assert render_template("{{FIRSTNAME}}", context) == "Lower"


def test_missing_name_renders_as_before():
    context = {"lastname": "Rao", "first_name": "Asha"}

    assert render_template("Hi {{firstName}}!", context) == "Hi !"
    assert (
        render_template("Hi {{firstName | fallback:friend}}!", context) == "Hi friend!"
    )
    assert render_template("Hi {{firstName | friend}}!", context) == "Hi friend!"


def test_empty_exact_value_is_not_replaced_by_another_spelling():
    for empty in ("", None):
        context = {"firstName": empty, "firstname": "Asha"}

        assert render_template("[{{firstName}}]", context) == "[]"
        assert render_template("{{firstName | fallback:friend}}", context) == "friend"


def test_only_the_first_name_is_matched_ignoring_case():
    context = {"customer": {"name": "Asha"}}

    assert render_template("{{Customer.name}}", context) == "Asha"
    assert render_template("{{customer.Name}}", context) == ""
    assert render_template("{{customer.Name | fallback:friend}}", context) == "friend"


def test_builtin_and_initial_context_names_are_not_matched_ignoring_case():
    context = {
        "current_time": "stored",
        "firstname": "Flat",
        "initial_context": {"firstname": "Nested"},
    }

    assert render_template("{{current_time}}", context) != "stored"
    assert render_template("{{Current_Time}}", context) == ""
    assert render_template("{{INITIAL_CONTEXT.firstname}}", context) == ""
    assert render_template("{{initial_context.firstName}}", context) == ""


def test_get_ignoring_case_uses_the_one_match():
    assert get_ignoring_case({"FirstName": "Asha"}, "firstName") == "Asha"
    assert get_ignoring_case({"firstname": "Asha"}, "FIRSTNAME") == "Asha"


def test_get_ignoring_case_prefers_the_lowercase_spelling_among_several():
    mapping = {"Name": "Title", "name": "Lower", "NAME": "Upper"}

    assert get_ignoring_case(mapping, "nAmE") == "Lower"
    assert get_ignoring_case(mapping, "NAME") == "Upper"


def test_get_ignoring_case_does_not_guess_between_several_without_lowercase():
    mapping = {"Name": "Title", "NAME": "Upper"}

    assert get_ignoring_case(mapping, "name") is None
    assert get_ignoring_case(mapping, "nAmE", "missing") == "missing"
    assert render_template("[{{name}}]", mapping) == "[]"


def test_get_ignoring_case_exact_key_wins_even_when_empty():
    assert get_ignoring_case({"Name": "", "name": "Asha"}, "Name") == ""
    assert get_ignoring_case({"Name": None, "name": "Asha"}, "Name", "x") is None


def test_get_ignoring_case_ignores_non_string_keys_and_misses():
    assert get_ignoring_case({1: "one", "a": "A"}, "B", "missing") == "missing"
    assert get_ignoring_case({1: "one"}, 2, "missing") == "missing"
    assert get_ignoring_case({1: "one"}, "1", "missing") == "missing"
