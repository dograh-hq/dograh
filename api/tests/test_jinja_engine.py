"""Unit tests for Dograh Sandboxed Jinja2 Engine."""

import pytest

from api.utils.jinja_engine import (
    render_jinja_string,
    validate_jinja_syntax,
)


def test_validate_valid_jinja_syntax():
    valid_template = (
        "Hello {{ name }}.\n"
        "{% if is_vip %}\n"
        "Welcome VIP!\n"
        "{% else %}\n"
        "Welcome guest!\n"
        "{% endif %}\n"
        "{% for item in items %}\n"
        "- {{ item }}\n"
        "{% endfor %}"
    )
    is_valid, error = validate_jinja_syntax(valid_template)
    assert is_valid is True
    assert error is None


def test_validate_unclosed_if_tag():
    invalid_template = "Hello {% if is_vip %} welcome VIP without closing"
    is_valid, error = validate_jinja_syntax(invalid_template)
    assert is_valid is False
    assert error is not None
    assert "Unexpected end of template" in error or "endif" in error.lower()


def test_validate_unclosed_for_tag():
    invalid_template = "Items: {% for item in items %}- {{ item }}"
    is_valid, error = validate_jinja_syntax(invalid_template)
    assert is_valid is False
    assert error is not None
    assert "Unexpected end of template" in error or "endfor" in error.lower()


def test_validate_legacy_syntax_is_accepted():
    legacy_template = "Hi {{ initial_context.first_name | fallback:there }}"
    is_valid, error = validate_jinja_syntax(legacy_template)
    assert is_valid is True
    assert error is None


def test_render_conditionals_and_loops():
    template = (
        "Hello {{ name }}.\n"
        "{% if is_vip %}"
        "Priority support."
        "{% else %}"
        "Standard support."
        "{% endif %}\n"
        "Orders:\n"
        "{% for order in orders %}"
        "- {{ order }}\n"
        "{% endfor %}"
    )
    context = {
        "name": "Sarah",
        "is_vip": True,
        "orders": ["Book", "Pen"],
    }
    rendered = render_jinja_string(template, context)
    assert "Hello Sarah." in rendered
    assert "Priority support." in rendered
    assert "Standard support." not in rendered
    assert "- Book" in rendered
    assert "- Pen" in rendered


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

    template = "{# dograh:jinja #}Hello {{ user_name }}! {% if is_vip %}VIP{% else %}Standard{% endif %}"
    rendered = engine._format_prompt(template)
    assert rendered == "Hello InitialUser! Standard"

    # Context updates dynamically when variables are extracted
    engine._call_context_vars = {"user_name": "UpdatedUser", "is_vip": True}
    assert engine._format_prompt(template) == "Hello UpdatedUser! VIP"


def test_validate_blocks_nested_loops():
    """Verify that nested for loops are rejected at validation time."""
    template = (
        "{% for a in items %}{% for b in a.subs %}{{ b }}{% endfor %}{% endfor %}"
    )
    is_valid, error = validate_jinja_syntax(template)
    assert is_valid is False
    assert "Nested loops are not permitted" in error


def test_validate_blocks_large_ranges():
    """Verify that loop ranges exceeding 50 are rejected at validation time."""
    template = "{% for i in range(100) %}{{ i }}{% endfor %}"
    is_valid, error = validate_jinja_syntax(template)
    assert is_valid is False
    assert "Loop range exceeds maximum limit of 50" in error


def test_validate_blocks_private_attributes():
    """Verify that private or dangerous attribute traversals are rejected at validation time."""
    template = "{{ user._secret_token }}"
    is_valid, error = validate_jinja_syntax(template)
    assert is_valid is False
    assert "Accessing system attribute '_secret_token' is not permitted" in error


def test_validate_blocks_forbidden_functions():
    """Verify that reflective or code execution functions are rejected at validation time."""
    template = "{{ eval('1 + 1') }}"
    is_valid, error = validate_jinja_syntax(template)
    assert is_valid is False
    assert "Function 'eval' is not permitted" in error


def test_validate_blocks_exponentiation():
    """Verify that ** exponentiation is blocked at validation time to prevent BigInt CPU hangs."""
    template = "{{ 2 ** 100 }}"
    is_valid, error = validate_jinja_syntax(template)
    assert is_valid is False
    assert "Exponentiation ('**') is not permitted" in error


def test_validate_blocks_file_inclusion_and_inheritance():
    """Verify that include, import, and extends are blocked at validation time."""
    for tag in (
        '{% include "/etc/passwd" %}',
        '{% import "os" as os %}',
        '{% extends "base.html" %}',
    ):
        is_valid, error = validate_jinja_syntax(tag)
        assert is_valid is False
        assert "File and module inclusion tags" in error


def test_validate_blocks_macros():
    """Verify that macro definitions are blocked to prevent infinite recursion."""
    template = "{% macro bomb() %}{{ bomb() }}{% endmacro %}"
    is_valid, error = validate_jinja_syntax(template)
    assert is_valid is False
    assert "Macro and function definitions are not permitted" in error


def test_validate_blocks_indirect_attribute_access():
    """Verify that attr filter and item subscript private lookups are blocked."""
    t1 = '{{ user | attr("_secret") }}'
    is_valid1, error1 = validate_jinja_syntax(t1)
    assert is_valid1 is False
    assert "Accessing system attribute via attr filter" in error1

    t2 = '{{ user["_token"] }}'
    is_valid2, error2 = validate_jinja_syntax(t2)
    assert is_valid2 is False
    assert "Accessing system attribute via item subscript" in error2


def test_validate_blocks_large_multiplication():
    """Verify that large string/list multiplication is rejected to prevent memory bombs."""
    template = '{{ "A" * 1000 }}'
    is_valid, error = validate_jinja_syntax(template)
    assert is_valid is False
    assert "Multiplication factor exceeds maximum allowable limit of 500" in error


def test_render_truncates_output_exceeding_max_chars():
    """Verify that outputs exceeding 64KB are capped to protect worker memory."""
    # 50 iterations * 1500 chars = 75,000 chars (> 65,536)
    template = "{% for i in range(50) %}" + ("A" * 1500) + "{% endfor %}"
    rendered = render_jinja_string(template, {})
    assert len(rendered) == 65536


def test_runtime_sandbox_blocks_memory_bomb_multiplication():
    """Verify that runtime binop interceptor blocks string multiplication exceeding 500."""
    template = '{{ "A" * factor }}'
    rendered = render_jinja_string(template, {"factor": 10000})
    assert rendered == template


def test_validate_blocks_range_with_start_and_stop():
    """Verify that range(start, stop) exceeding 50 iterations is blocked in AST."""
    is_valid, error = validate_jinja_syntax(
        "{% for i in range(0, 100) %}{{ i }}{% endfor %}"
    )
    assert is_valid is False
    assert "Loop range exceeds maximum limit of 50" in error


def test_runtime_sandbox_blocks_range_exceeding_max():
    """Verify that runtime safe_range blocks dynamic ranges exceeding 50 iterations."""
    template = "{% for i in range(n) %}{{ i }}{% endfor %}"
    rendered = render_jinja_string(template, {"n": 100})
    assert rendered == template


def test_runtime_sandbox_blocks_chained_multiplication():
    """Verify that chained multiplication exceeding 64KB is intercepted."""
    template = "{{ ('A' * 500) * 500 }}"
    rendered = render_jinja_string(template, {})
    assert rendered == template


def test_default_filter_accepts_boolean_flag():
    """Verify that the default filter supports Jinja's boolean=True parameter."""
    template = "{{ empty_list | default('fallback', true) }}"
    rendered = render_jinja_string(template, {"empty_list": []})
    assert rendered == "fallback"


def test_current_weekday_inherits_template_timezone():
    """Verify that bare current_weekday inherits timezone from current_time in same template."""
    template = "{{ current_time_America/New_York }} on a {{ current_weekday }}"
    rendered = render_jinja_string(template, {})
    assert "EDT" in rendered or "EST" in rendered
    assert "on a " in rendered


def test_context_variable_named_range_does_not_crash_loops():
    """Verify that CRM variables named 'range' preserve both direct {{ range }} access and loops."""
    template = (
        "Direct range: {{ range }}\n"
        "InitialContext range: {{ initial_context.range }}\n"
        "Items: {% for i in range(3) %}{{ i }}{% endfor %}"
    )
    context = {"range": "$100k-$150k"}
    rendered = render_jinja_string(template, context)
    assert "Direct range: $100k-$150k" in rendered
    assert "InitialContext range: $100k-$150k" in rendered
    assert "Items: 012" in rendered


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


def test_validate_and_runtime_block_allocating_string_methods():
    """Verify that string methods with huge width/tabsize are rejected at save and runtime, and replace expansion is blocked at runtime."""
    # 1. ljust width check
    huge_template = "{{ 'x'.ljust(1000000000) }}"
    is_valid, err = validate_jinja_syntax(huge_template)
    assert not is_valid
    assert err is not None
    assert "exceeds maximum allowable limit" in err

    with pytest.raises(OverflowError):
        render_jinja_string(huge_template, {}, raise_on_error=True)

    # 2. expandtabs tabsize check
    huge_tab_template = "{{ 'x\t'.expandtabs(1000000000) }}"
    is_valid_tab, err_tab = validate_jinja_syntax(huge_tab_template)
    assert not is_valid_tab
    assert err_tab is not None
    assert "exceeds maximum allowable limit" in err_tab

    with pytest.raises(OverflowError):
        render_jinja_string(huge_tab_template, {}, raise_on_error=True)

    # 3. replace expansion memory bomb check
    huge_replace_template = "{{ ('x' * 500).replace('x', 'y' * 500) }}"
    with pytest.raises(OverflowError):
        render_jinja_string(huge_replace_template, {}, raise_on_error=True)


def test_range_preserves_native_types_and_resolves_cleanly():
    """Verify range resolves correctly when missing, numeric, string, None, or in loops."""
    # 1. Missing from context: renders empty and triggers fallback without leaking function repr
    t_missing = "{{ range }} | {{ range | fallback:N/A }} | {% for i in range(3) %}{{ i }}{% endfor %}"
    res_missing = render_jinja_string(t_missing, {})
    assert res_missing == " | N/A | 012"

    # 2. Integer in context: preserves numeric arithmetic while safe range() loop still works
    t_int = "{{ range + 15 }} | {% for i in range(2) %}{{ i }}{% endfor %}"
    res_int = render_jinja_string(t_int, {"range": 100})
    assert res_int == "115 | 01"

    # 3. None in context: renders empty string without leaking None literal
    t_none = "'{{ range }}' | {% for i in range(2) %}{{ i }}{% endfor %}"
    res_none = render_jinja_string(t_none, {"range": None})
    assert res_none == "'' | 01"


def test_security_error_reraised_when_raise_on_error_true():
    """Verify that SSTI security violations are raised when raise_on_error=True."""
    from jinja2.exceptions import SecurityError

    malicious = "{{ [].__class__.__mro__ }}"
    with pytest.raises(SecurityError):
        render_jinja_string(malicious, {}, raise_on_error=True)


def test_collection_multiplication_bounds_and_streaming_json_serialization():
    """Verify that collection multiplication is bounded to 50 and JSON output streaming prevents memory exhaustion."""
    # 1. Collection multiplication capped in sandbox
    with pytest.raises(OverflowError, match="Collection multiplication"):
        render_jinja_string("{{ [1] * 100 }}", {}, raise_on_error=True)

    with pytest.raises(OverflowError, match="Collection multiplication"):
        render_jinja_string("{{ ([1] * 30) * 30 }}", {}, raise_on_error=True)

    # 2. Collection multiplication capped at save-time AST validation
    is_valid, err = validate_jinja_syntax("{{ [1] * 100 }}")
    assert not is_valid
    assert err is not None
    assert "Collection multiplication factor" in err

    # 3. Streaming JSON serialization prevents allocating oversized JSON strings
    # Create large list in context that exceeds MAX_RENDERED_PROMPT_CHARS (64 KB)
    large_list = ["A" * 1000] * 70  # 70 KB > 64 KB
    with pytest.raises(OverflowError, match="JSON serialization exceeds maximum"):
        render_jinja_string("{{ items }}", {"items": large_list}, raise_on_error=True)

    with pytest.raises(OverflowError, match="JSON serialization exceeds maximum"):
        render_jinja_string(
            "{{ items | tojson }}", {"items": large_list}, raise_on_error=True
        )

    # In live telephony (raise_on_error=False), gracefully falls back without crashing worker
    fallback_result = render_jinja_string(
        "{{ items }}", {"items": large_list}, raise_on_error=False
    )
    assert fallback_result == "{{ items }}"

    # 4. Scalar upfront check prevents materializing giant chunks
    huge_scalar = {"bio": "A" * 70_000}
    with pytest.raises(OverflowError, match="JSON serialization exceeds maximum"):
        render_jinja_string("{{ data }}", {"data": huge_scalar}, raise_on_error=True)

    # 5. tojson filter does not allow overriding max_chars limit from template
    with pytest.raises(TypeError):
        render_jinja_string(
            "{{ items | tojson(9999999) }}", {"items": [1, 2]}, raise_on_error=True
        )


def test_compact_json_list_with_if_block():
    """Verify that a list of 50 objects with multiple fields renders cleanly with if blocks without overflowing."""
    items = [{"id": i, "name": f"item_{i}"} for i in range(50)]
    template = "{% if is_vip %}VIP{% else %}Standard{% endif %} Items: {{ items }}"
    res = render_jinja_string(template, {"is_vip": True, "items": items})
    assert "VIP Items: [" in res
    assert "item_49" in res


def test_missing_crm_field_tojson_does_not_crash():
    """Verify that undefined CRM fields passed to tojson safely resolve without TypeError or fallback."""
    template = "CRM: {{ missing_crm_field | tojson }}"
    res = render_jinja_string(template, {})
    assert res == "CRM: "


def test_tojson_preserves_none_as_null():
    """Verify that explicit None passed to tojson serializes as null, while Undefined serializes as empty."""
    template = "Val: {{ val | tojson }} | Missing: {{ missing | tojson }}"
    res = render_jinja_string(template, {"val": None})
    assert res == "Val: null | Missing: "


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


def test_arithmetic_subtraction_vs_hyphenated_identifiers():
    """Verify that numeric subtraction like {{ total-1 }} remains arithmetic while {{ total-count }} resolves variable."""
    template = "{{ total-1 }} | {{ total - 1 }} | {{ total-count }}"
    res = render_jinja_string(template, {"total": 10, "total-count": 5})
    assert res == "9 | 9 | 5"


def test_extract_template_variables_literal_hyphen_marker():
    """Verify that literal customer__hyphen__name is not falsely decoded to customer-name,
    and plain text labels in prompts do not distort variable extraction."""
    from api.services.workflow.workflow_graph import extract_template_variables

    # 1. Hyphenated legacy variable
    vars1 = extract_template_variables("{# dograh:jinja #}Hello {{ customer-name }}")
    assert vars1 == {"customer-name"}

    # 2. Literal variable with __hyphen__ in its actual name
    vars2 = extract_template_variables(
        "{# dograh:jinja #}Hello {{ customer__hyphen__name }}"
    )
    assert vars2 == {"customer__hyphen__name"}

    # 3. Prompt label containing customer__hyphen__name prose while referencing {{ customer-name }}
    vars3 = extract_template_variables(
        "{# dograh:jinja #}customer__hyphen__name: {{ customer-name }}"
    )
    assert vars3 == {"customer-name"}

    # 4. Prompt label containing customer-name prose while referencing {{ customer__hyphen__name }}
    vars4 = extract_template_variables(
        "{# dograh:jinja #}customer-name: {{ customer__hyphen__name }}"
    )
    assert vars4 == {"customer__hyphen__name"}

    # 5. Nested field with hyphens does not pollute root symbol map
    vars5 = extract_template_variables(
        "{# dograh:jinja #}{{ customer__hyphen__name }} {{ crm.customer-name }}"
    )
    assert vars5 == {"customer__hyphen__name"}

    # 6. Numeric hyphenated keys (e.g. customer-123, phone-1) are preserved
    vars6 = extract_template_variables(
        "{# dograh:jinja #}Call {{ customer-123 }} at {{ phone-1 }}"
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


def test_arithmetic_precedence_and_chained_subtraction():
    """Verify that Jinja arithmetic with operators and chained numbers preserves standard evaluation order."""
    from api.services.workflow.workflow_graph import extract_template_variables

    # 1. Multiplication precedence in math expression: total - (1 * 2) = 8
    res_mult = render_jinja_string("{{ total-1*2 }}", {"total": 10})
    assert res_mult == "8"
    assert extract_template_variables("{# dograh:jinja #}{{ total-1*2 }}") == {"total"}

    # 2. Chained subtraction: (total - 1) - 2 = 7
    res_chain = render_jinja_string("{{ total-1-2 }}", {"total": 10})
    assert res_chain == "7"
    assert extract_template_variables("{# dograh:jinja #}{{ total-1-2 }}") == {"total"}

    # 3. Numeric hyphenated variable still preserved
    res_cust = render_jinja_string("{{ customer-123 }}", {"customer-123": "Alice"})
    assert res_cust == "Alice"
    assert extract_template_variables("{# dograh:jinja #}{{ customer-123 }}") == {
        "customer-123"
    }


def test_blocks_string_modulo_formatting_while_preserving_numeric_modulo():
    """Verify that printf-style string '%' formatting is blocked while numeric modulo still works."""
    from jinja2.exceptions import SecurityError

    # Static validation rejects string '%' formatting
    is_valid, err = validate_jinja_syntax("{{ '%1000000000s' % 'x' }}")
    assert is_valid is False
    assert err is not None and "%" in err

    # Runtime sandbox blocks string '%' formatting (both constant and dynamic left operands)
    assert render_jinja_string("{{ '%1000000000s' % 'x' }}", {}) == ""
    with pytest.raises(SecurityError):
        render_jinja_string(
            "{{ (fmt | string) % 'x' }}", {"fmt": "%1000000000s"}, raise_on_error=True
        )

    # Numeric modulo and Jinja {% ... %} tags continue to work normally
    assert validate_jinja_syntax("{% if idx % 2 == 0 %}even{% endif %}") == (True, None)
    assert (
        render_jinja_string(
            "{% for i in range(4) %}{% if i % 2 == 0 %}{{ i }}{% endif %}{% endfor %}",
            {},
        )
        == "02"
    )


def test_filter_allowlist_blocks_amplifying_filters_and_allows_safe_filters():
    """Verify that disallowed filters (format, center, indent, batch, slice) are rejected while safe filters work."""
    from jinja2.exceptions import TemplateAssertionError

    from api.utils.jinja_engine import get_jinja_env

    disallowed_templates = [
        "{{ '%1000000000s' | format('x') }}",
        "{{ 'x' | center(1000000000) }}",
        "{{ 'x' | indent(1000000000, true) }}",
        "{{ [1] | batch(1000000000, 'x') | list }}",
        "{{ [1] | slice(1000000000, 'x') | list }}",
        "{{ 'x y' | wordwrap(1) }}",
        "{{ {'a': 1} | pprint }}",
        "{{ {'a': 1} | xmlattr }}",
    ]
    for tpl in disallowed_templates:
        is_valid, err = validate_jinja_syntax(tpl)
        assert is_valid is False
        assert err is not None and "not permitted" in err
        with pytest.raises(TemplateAssertionError):
            render_jinja_string(tpl, {}, raise_on_error=True)

    env = get_jinja_env()
    for name in (
        "format",
        "center",
        "indent",
        "batch",
        "slice",
        "wordwrap",
        "pprint",
        "xmlattr",
        "urlize",
    ):
        assert name not in env.filters

    # Safe allowlisted filters (including d alias) continue to work
    assert (
        render_jinja_string(
            "{{ name | trim | title }} | {{ empty_val | d('fallback') }} | {{ items | join(', ') }}",
            {"name": "  alice  ", "empty_val": "", "items": ["a", "b"]},
        )
        == "Alice | fallback | a, b"
    )


def test_validate_blocks_deeply_nested_loops_inside_conditionals():
    """Verify that loops nested inside if/else blocks within an outer loop are still rejected."""
    nested_in_if = (
        "{% for a in range(10) %}"
        "{% if true %}{% for b in range(10) %}{{ b }}{% endfor %}{% endif %}"
        "{% endfor %}"
    )
    is_valid, err = validate_jinja_syntax(nested_in_if)
    assert is_valid is False
    assert err is not None and "Nested loops are not permitted" in err

    nested_in_else = (
        "{% for a in items %}{{ a }}{% else %}"
        "{% for b in fallback_items %}{{ b }}{% endfor %}"
        "{% endfor %}"
    )
    is_valid_else, err_else = validate_jinja_syntax(nested_in_else)
    assert is_valid_else is False
    assert err_else is not None and "Nested loops are not permitted" in err_else


def test_blocks_recursive_loops_and_enforces_runtime_iteration_budget():
    """Verify recursive loops are rejected and total per-render loop iterations are capped at 500."""
    from jinja2.exceptions import SecurityError

    # 1. Recursive loop blocked both statically and at compile/render time
    rec_tpl = "{% for item in items recursive %}{{ loop(item.children) }}{% endfor %}"
    is_valid, err = validate_jinja_syntax(rec_tpl)
    assert is_valid is False
    assert err is not None and "Recursive loops are not permitted" in err
    with pytest.raises(SecurityError):
        render_jinja_string(rec_tpl, {"items": []}, raise_on_error=True)

    # 2. Silent large iterable (with loop filter) is stopped by runtime iteration budget
    silent_huge = "{% for i in items if false %}{{ i }}{% endfor %}"
    with pytest.raises(OverflowError):
        render_jinja_string(silent_huge, {"items": range(5000)}, raise_on_error=True)

    # 3. Sequential loops exceeding 500 total iterations are stopped at runtime
    sequential_many = "".join("{% for i in range(50) %}{% endfor %}" for _ in range(11))
    with pytest.raises(OverflowError):
        render_jinja_string(sequential_many, {}, raise_on_error=True)

    # 4. Iteration budget is strictly per-render (repeated renders of 50-item cached template succeed)
    tpl = "{% for i in range(50) %}{{ i }}{% endfor %}"
    for _ in range(12):
        assert len(render_jinja_string(tpl, {})) > 0


def test_literal_hyphen_marker_does_not_collide_at_render_time(caplog):
    """Verify literal __hyphen__ keys and hyphenated keys resolve independently without collisions."""
    from api.services.workflow.workflow_graph import extract_template_variables

    ctx = {
        "customer__hyphen__name": "Bob",
        "customer-name": "Alice",
        "dograh_h_0_": "Sentinel",
        "crm": {"customer__hyphen__name": "NestedBob", "customer-name": "NestedAlice"},
    }

    assert render_jinja_string("{{ customer__hyphen__name }}", ctx) == "Bob"
    assert render_jinja_string("{{ customer-name }}", ctx) == "Alice"
    assert (
        render_jinja_string(
            "{{ customer__hyphen__name }} / {{ customer-name }} / {{ dograh_h_0_ }}",
            ctx,
        )
        == "Bob / Alice / Sentinel"
    )
    assert render_jinja_string("{{ crm.customer__hyphen__name }}", ctx) == "NestedBob"
    assert extract_template_variables(
        "{# dograh:jinja #}{{ customer__hyphen__name }}"
    ) == {"customer__hyphen__name"}
    assert extract_template_variables("{# dograh:jinja #}{{ customer-name }}") == {
        "customer-name"
    }

    # Missing hyphenated variable logs original name (not internal alias) and supports default()
    assert render_jinja_string("{{ missing-field | default('there') }}", {}) == "there"
    caplog.clear()
    assert render_jinja_string("{{ missing-field | lower }}", {}) == ""
    assert any("missing-field" in rec.message for rec in caplog.records)
    assert not any("dograh_h_" in rec.message for rec in caplog.records)

    # Internal _alias_map / _default_tz must not leak into template rendering or initial_context JSON
    assert render_jinja_string("{{ _alias_map }}|{{ _default_tz }}", ctx) == "|"
    rendered_ic = render_jinja_string(
        "{{ initial_context | tojson }}", {"customer-name": "Alice"}
    )
    assert "_alias_map" not in rendered_ic
