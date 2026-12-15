"""Unit tests for Dograh Sandboxed Jinja2 Engine."""

import pytest

from api.services.workflow.jinja_validation import validate_workflow_jinja_templates
from api.utils.jinja_engine import (
    render_jinja_string,
    validate_jinja_syntax,
)
from api.utils.template_renderer import render_template


def test_validate_unclosed_if_tag():
    invalid_template = "Hello {% if is_vip %} welcome VIP without closing"
    is_valid, error = validate_jinja_syntax(invalid_template)
    assert is_valid is False
    assert error is not None
    assert "Unexpected end of template" in error or "endif" in error.lower()


def test_validate_legacy_syntax_is_accepted():
    legacy_template = "Hi {{ initial_context.first_name | fallback:there }}"
    is_valid, error = validate_jinja_syntax(legacy_template)
    assert is_valid is True
    assert error is None


def test_render_missing_variable_does_not_crash():
    template = "Hello {{ missing_var }}, welcome!"
    rendered = render_jinja_string(template, {})
    assert rendered == "Hello , welcome!"


def test_render_undefined_variable_in_condition_evaluates_falsy():
    # 1. Undefined in boolean check
    t_bool = "{% if uncollected_val %}Has val{% else %}No val{% endif %}"
    assert render_jinja_string(t_bool, {}) == "No val"

    # 2. Undefined in numeric comparison (> 500)
    t_comp = "{% if loan_amount > 500 %}Large loan{% else %}No/Small loan{% endif %}"
    assert render_jinja_string(t_comp, {}) == "No/Small loan"

    # 3. Undefined in equality check
    t_eq = "{% if tier == 'gold' %}VIP{% else %}Standard{% endif %}"
    assert render_jinja_string(t_eq, {}) == "Standard"


def test_render_legacy_fallback_syntax():
    template = "Hi {{ name | fallback:friend }}"
    assert render_jinja_string(template, {}) == "Hi friend"
    assert render_jinja_string(template, {"name": "Bob"}) == "Hi Bob"

    template_single_pipe = "Hi {{ name | friend }}"
    assert render_jinja_string(template_single_pipe, {}) == "Hi friend"
    assert render_jinja_string(template_single_pipe, {"name": "Bob"}) == "Hi Bob"


def test_render_clock_variables():
    template = "Today is {{ current_weekday }} at {{ current_time }}."
    rendered = render_jinja_string(template, {})
    assert "Today is " in rendered
    assert "{{" not in rendered


def test_render_initial_context_flat_and_nested():
    template = "Hi {{ initial_context.user_name }}"

    # When context is flat
    rendered_flat = render_jinja_string(template, {"user_name": "FlatUser"})
    assert rendered_flat == "Hi FlatUser"

    # When context is explicitly nested
    rendered_nested = render_jinja_string(
        template, {"initial_context": {"user_name": "NestedUser"}}
    )
    assert rendered_nested == "Hi NestedUser"


def test_ssti_security_exploit_is_blocked():
    """Verify that Python introspection / sandbox escape exploits fail."""
    exploit_template = "{{ ''.__class__.__mro__[1].__subclasses__() }}"
    # In our hardened sandbox, accessing __class__ is unsafe
    rendered = render_jinja_string(exploit_template, {})
    # It must not output subclasses or run code
    assert "subclasses" not in rendered
    assert "class" not in rendered


def test_format_prompt_dynamic_context(monkeypatch):
    """Verify PipecatEngine prompt formatting dynamically reflects updated call context vars."""
    import speechmatics.agent_stt

    monkeypatch.setattr(
        speechmatics.agent_stt,
        "SUPPORTED_SAMPLE_RATES",
        (8000, 16000, 44100, 48000),
        raising=False,
    )

    from api.services.workflow.pipecat_engine import PipecatEngine

    engine = PipecatEngine.__new__(PipecatEngine)
    engine._call_context_vars = {"user_name": "InitialUser", "is_vip": False}

    template = "{% if true %}{% endif %}Hello {{ user_name }}! {% if is_vip %}VIP{% else %}Standard{% endif %}"
    rendered = engine._format_prompt(template)
    assert rendered == "Hello InitialUser! Standard"

    # Context updates dynamically when variables are extracted
    engine._call_context_vars = {"user_name": "UpdatedUser", "is_vip": True}
    assert engine._format_prompt(template) == "Hello UpdatedUser! VIP"


def test_current_weekday_inherits_template_timezone():
    """Verify that bare current_weekday inherits timezone from current_time in same template."""
    template = "{{ current_time_America/New_York }} on a {{ current_weekday }}"
    rendered = render_jinja_string(template, {})
    assert "EDT" in rendered or "EST" in rendered
    assert "on a " in rendered


def test_template_renderer_no_double_expansion():
    """Verify that templates do not double-expand {{ }} present inside supplied context values."""
    from api.utils.template_renderer import render_template

    template = "Message: {{ message }}"
    context = {"message": "Use {{ code }}", "code": "SECRET_123"}
    rendered = render_template(template, context)
    assert rendered == "Message: Use {{ code }}"


def test_template_renderer_legacy_token_hyphen_fallback():
    """Verify that hyphenated tokens fall back to legacy renderer and resolve correctly."""
    from api.utils.template_renderer import render_template

    template = "Hello {{ customer-name }}"
    context = {"customer-name": "Alice"}
    rendered = render_template(template, context)
    assert rendered == "Hello Alice"


def test_invalid_timezone_fails_silently():
    """Verify that non-existent timezone strings return empty string without raising."""
    template = "Time: '{{ current_time_Invalid_Zone_12345 }}'"
    rendered = render_jinja_string(template, {})
    assert rendered == "Time: ''"


def test_dotted_path_hyphenated_keys_resolution():
    """Verify that dotted access on nested dicts with hyphenated keys resolves correctly."""
    context = {
        "initial_context": {
            "customer-name": "Alice",
            "order-id": 12345,
        },
        "crm": {
            "user-profile": {
                "first-name": "Bob",
            }
        },
    }
    template = "Name: {{ initial_context.customer-name }}, Order: {{ initial_context.order-id }}, First: {{ crm.user-profile.first-name }}"
    res = render_jinja_string(template, context)
    assert res == "Name: Alice, Order: 12345, First: Bob"


def test_escaped_quotes_inside_string_literals():
    """Verify that escaped quotes inside string literals do not corrupt identifiers or preprocessing."""
    template = r"""Quote: {{ "a-b\"c-d" }} | Single: {{ 'x-y\'z' }}"""
    res = render_jinja_string(template, {})
    assert 'Quote: a-b"c-d' in res
    assert "Single: x-y'z" in res


def test_extract_template_variables_literal_hyphen_marker():
    """Verify that literal customer__hyphen__name is not falsely decoded to customer-name,
    and plain text labels in prompts do not distort variable extraction."""
    from api.services.workflow.workflow_graph import extract_template_variables

    # 1. Hyphenated legacy variable
    vars1 = extract_template_variables(
        "{% if true %}{% endif %}Hello {{ customer-name }}"
    )
    assert vars1 == {"customer-name"}

    # 2. Literal variable with __hyphen__ in its actual name
    vars2 = extract_template_variables(
        "{% if true %}{% endif %}Hello {{ customer__hyphen__name }}"
    )
    assert vars2 == {"customer__hyphen__name"}

    # 3. Prompt label containing customer__hyphen__name prose while referencing {{ customer-name }}
    vars3 = extract_template_variables(
        "{% if true %}{% endif %}customer__hyphen__name: {{ customer-name }}"
    )
    assert vars3 == {"customer-name"}

    # 4. Prompt label containing customer-name prose while referencing {{ customer__hyphen__name }}
    vars4 = extract_template_variables(
        "{% if true %}{% endif %}customer-name: {{ customer__hyphen__name }}"
    )
    assert vars4 == {"customer__hyphen__name"}

    # 5. Nested field with hyphens does not pollute root symbol map
    vars5 = extract_template_variables(
        "{% if true %}{% endif %}{{ customer__hyphen__name }} {{ crm.customer-name }}"
    )
    assert vars5 == {"customer__hyphen__name"}

    # 6. Numeric hyphenated keys (e.g. customer-123, phone-1) are preserved
    vars6 = extract_template_variables(
        "{% if true %}{% endif %}Call {{ customer-123 }} at {{ phone-1 }}"
    )
    assert vars6 == {"customer-123", "phone-1"}


def test_clock_variables_with_hyphenated_iana_timezones():
    """Verify that clock variables with hyphenated IANA timezones (e.g. America/Port-au-Prince) render accurately."""
    res = render_jinja_string(
        "Time: {{ current_time_America/Port-au-Prince }} | Day: {{ current_weekday_America/Port-au-Prince }}"
    )
    assert "Time: 20" in res
    assert "EST" in res or "EDT" in res
    weekday = res.split("Day: ")[1]
    assert weekday in {
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday",
    }


@pytest.mark.parametrize(
    "template",
    [
        "{% for entry in entries %}{{ entry }}{% endfor %}",
        "{% set name = 'new' %}",
        "{{ amount * 2 }}",
        "{{ value.method() }}",
        "{{ customer._private }}",
        "{{ data[key] }}",
        "{{ name | join }}",
        "{{ name | upper(1) }}",
        "{% include 'other' %}",
    ],
)
def test_unsupported_templates_are_rejected_at_validation_and_render(template):
    assert validate_jinja_syntax(template)[0] is False
    assert render_jinja_string(template, {}) == ""


def test_only_referenced_scalar_data_is_exposed():
    class ApplicationObject:
        @property
        def name(self):
            pytest.fail("Renderer accessed a Python attribute")

    assert (
        render_jinja_string("{{ customer.name }}", {"customer": ApplicationObject()})
        == ""
    )
    assert (
        render_jinja_string("{{ customer }}", {"customer": ApplicationObject()}) == ""
    )
    assert (
        render_jinja_string("{{ items[0].name }}", {"items": [{"name": "Ada"}]})
        == "Ada"
    )


def test_total_output_is_bounded():
    assert render_jinja_string("{{ a }}", {"a": "x" * 40_000}) == "x" * 40_000
    assert render_jinja_string("{{ a }}{{ a }}", {"a": "x" * 40_000}) == ""


@pytest.mark.parametrize("value", [[], {"secret": "value"}, "x" * 70000])
def test_invalid_field_is_local_to_its_placeholder(value):
    data = {"show": False, "notes": value}
    assert (
        render_jinja_string(
            "{% if show %}{{ notes }}{% else %}Welcome{% endif %}", data
        )
        == "Welcome"
    )
    assert (
        render_jinja_string("Welcome {{ notes | default('back') }}", data)
        == "Welcome back"
    )


def test_signed_numeric_thresholds():
    template = (
        "{% if balance < -10.5 %}low{% elif balance > +10 %}high{% else %}ok{% endif %}"
    )
    assert validate_jinja_syntax(template) == (True, None)
    assert [render_jinja_string(template, {"balance": n}) for n in (-11, 0, 11)] == [
        "low",
        "ok",
        "high",
    ]
    assert not validate_jinja_syntax("{{ -balance }}")[0]


def test_alias_collision_preserves_both_fields():
    assert (
        render_jinja_string(
            "{{ customer-name }} / {{ dograh_h_0_ }}",
            {"customer-name": "Ada", "dograh_h_0_": "Bo"},
        )
        == "Ada / Bo"
    )


@pytest.mark.parametrize("operator", ["<", "<=", ">", ">="])
def test_missing_ordered_comparison_selects_else(operator):
    template = "{% if missing " + operator + " 2 %}yes{% else %}no{% endif %}"
    assert render_jinja_string(template, {}) == "no"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("45", "late"),
        (" 45 ", "late"),
        ("030", "ok"),
        (45, "late"),
        ("N/A", "unknown"),
        ("", "unknown"),
        ("1,200", "unknown"),
    ],
)
def test_text_field_compares_with_number_both_ways(value, expected):
    # Campaign CSV values always arrive as text.
    templates = [
        "{% if days > 30 %}late{% elif days <= 30 %}ok{% else %}unknown{% endif %}",
        "{% if 30 < days %}late{% elif 30 >= days %}ok{% else %}unknown{% endif %}",
    ]
    for template in templates:
        assert render_jinja_string(template, {"days": value}) == expected


@pytest.mark.parametrize(
    ("value", "limit", "expected"),
    [
        # Past 2**53 a float cannot tell neighbouring whole numbers apart.
        ("9007199254740993", "9007199254740992", "late"),
        ("9007199254740993", "9007199254740992.0", "late"),
        ("9007199254740992", "9007199254740992", "ok"),
        ("9007199254740991", "9007199254740992", "ok"),
        ("30.5", "30", "late"),
        ("30.5", "30.5", "ok"),
        ("1e3", "999", "late"),
        # Past Python's 4300-digit int limit the text is not a usable number.
        ("9" * 5000, "30", "unknown"),
    ],
)
def test_text_field_compares_large_whole_numbers_exactly(value, limit, expected):
    templates = [
        "{% if days > LIMIT %}late{% elif days <= LIMIT %}ok{% else %}unknown{% endif %}",
        "{% if LIMIT < days %}late{% elif LIMIT >= days %}ok{% else %}unknown{% endif %}",
    ]
    for template in templates:
        rendered = render_jinja_string(
            template.replace("LIMIT", limit), {"days": value}
        )
        assert rendered == expected


def test_numeric_text_field_equality_stays_textual():
    template = (
        "{% if account == 7 %}number{% else %}no number{% endif %} / "
        '{% if account == "007" %}text{% else %}no text{% endif %}'
    )
    assert render_jinja_string(template, {"account": "007"}) == "no number / text"


def test_numeric_text_field_prints_and_matches_as_text():
    template = (
        "{{ account }}{% if account > 0 %} due{% endif %}"
        '{% if account == "007" %} matched{% endif %}'
    )
    assert render_jinja_string(template, {"account": "007"}) == "007 due matched"


def test_boolean_default_and_private_alias_field():
    assert (
        render_jinja_string("{{ value | default('none', true) }}", {"value": 0})
        == "none"
    )
    assert render_jinja_string("{{ value | default('none') }}", {"value": 0}) == "0"
    assert not validate_jinja_syntax("{{ _alias_map }}")[0]


# Names written with combining marks, which \w does not match.
@pytest.mark.parametrize("name", ["नाम", "ชื่อ", "café"])
def test_bare_fallback_works_for_names_with_combining_marks(name):
    template = f"{{{{ {name} | friend }}}}"
    assert render_template(template, {name: "Asha"}) == "Asha"
    assert render_template(template, {}) == "friend"
    assert (
        validate_workflow_jinja_templates(
            {"nodes": [{"id": "1", "data": {"prompt": template}}]}
        )
        == []
    )
    # Next to a real Jinja tag, the tag must still be evaluated, not sent as text.
    mixed = "{% if tier == 'gold' %}VIP {% endif %}" + template
    assert render_template(mixed, {"tier": "gold"}) == "VIP friend"


@pytest.mark.parametrize("name", ["नाम", "ชื่อ", "café"])
def test_combining_marks_preserve_jinja_filters(name):
    template = f"{{{{ {name} | upper }}}}"
    assert render_template(template, {name: "asha"}) == "ASHA"
    assert render_template(template, {}) == ""


def test_combining_marks_in_nested_field_with_fallback():
    template = "{% if ok %}{{ user.नाम | friend }}{% endif %}"
    assert render_template(template, {"ok": True, "user": {"नाम": "Asha"}}) == "Asha"
    assert render_template(template, {"ok": True}) == "friend"
    assert render_template(template, {"ok": False}) == ""


def test_symbol_is_not_accepted_as_a_jinja_field():
    template = "{{ ☕ | friend }}"
    for prompt in (template, "{% if ok %}" + template + "{% endif %}"):
        assert validate_workflow_jinja_templates(
            {"nodes": [{"id": "1", "data": {"prompt": prompt}}]}
        )
