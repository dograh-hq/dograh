"""Campaign column lookup is local to a call and shared by its renderers."""

import json
from types import SimpleNamespace

import pytest

from api.services.pipecat.pre_call_fetch import _render_context
from api.services.workflow.initial_context import (
    merge_external_initial_context,
    run_template_context,
)
from api.services.workflow.prompt_variables import (
    call_variable_context,
    resolve_call_variables,
)
from api.services.workflow.tools.custom_tool import _resolve_preset_parameters
from api.utils.template_renderer import (
    render_body_template,
    render_template,
    render_url_template,
)


def campaign(values):
    return run_template_context(SimpleNamespace(campaign_id=7, initial_context=values))


@pytest.mark.parametrize("stored", ["firstName", "firstname", "FIRSTNAME"])
def test_lookup_is_lazy_and_shared_across_renderers_and_copies(stored):
    original = {stored: "Jane", "Straße": "Main", "is_retry": True, "campaign_id": 7}
    initial = campaign(original)
    assert render_template("{{" + stored + "}}", initial) == "Jane"
    assert "index" not in vars(initial.columns)
    assert render_template("{{FirstName | friend}}", initial) == "Jane"
    index = initial.columns.index
    assert index == {"firstname": stored, "strasse": "Straße"}
    merged = merge_external_initial_context(initial, {"extraField": "fetch"})
    context = call_variable_context(merged, {"rank": "gold"})
    assert (
        render_template(
            "{% if firstname == 'Jane' %}{{ initial_context.STRASSE }}{% endif %}",
            context,
        )
        == "Main"
    )
    assert render_template("{{initial_context.FIRSTNAME}}", initial) == "Jane"
    assert resolve_call_variables([("node", "{{FirstName}}")], context) == {
        "FirstName": "Jane"
    }
    pre_call = _render_context(initial, 1, 2)
    assert (
        render_url_template("https://example.org/{{FirstName}}", pre_call)
        == "https://example.org/Jane"
    )
    assert render_body_template({"street": "{{STRASSE}}"}, pre_call) == {
        "street": "Main"
    }
    assert _resolve_preset_parameters(
        {
            "preset_parameters": [
                {"name": "user", "value_template": "{{initial_context.FirstName}}"}
            ]
        },
        merged,
        {},
    ) == {"user": "Jane"}
    assert merged.columns.index is pre_call.columns.index is index
    assert json.loads(json.dumps(initial)) == original
    assert "FirstName" not in initial


def test_case_fallback_only_applies_to_campaign_columns():
    values = {
        "firstName": "Jane",
        "campaign_id": 7,
        "runtime_configuration": {"token": "private"},
    }
    ordinary = run_template_context(
        SimpleNamespace(campaign_id=None, initial_context=values)
    )
    assert render_template("{{firstname | friend}}", ordinary) == "friend"
    initial = merge_external_initial_context(campaign(values), {"extraField": "fetch"})
    context = call_variable_context(
        initial, {"firstname": None, "CaseSensitive": "value"}
    )
    for key in [
        "firstname",
        "CASESENSITIVE",
        "gathered_context.casesensitive",
        "EXTRAFIELD",
        "CAMPAIGN_ID",
        "RUNTIME_CONFIGURATION.token",
    ]:
        assert render_template("{{" + key + " | missing}}", context) == "missing"
        assert (
            render_template("{% if " + key + " %}bad{% else %}ok{% endif %}", context)
            == "ok"
        )
    assert render_template("{{initial_context.firstname}}", context) == "Jane"


def test_ambiguous_old_context_uses_only_exact_matches():
    initial = campaign({"Name": "A", "name": "B"})
    assert (
        render_template("{{Name}} {{name}} {{NAME | missing}}", initial)
        == "A B missing"
    )


def test_exact_overrides_do_not_become_aliases_for_extracted_fields():
    initial = campaign({"firstName": "Jane"})
    context = call_variable_context(initial, {"firstName": "extracted"})
    assert render_template("{{firstName}} {{firstname}}", context) == "extracted Jane"
    assert render_template("{% if firstname == 'Jane' %}ok{% endif %}", context) == "ok"


def test_campaign_transfer_mapping_matches_only_the_column():
    from api.services.workflow.tools.transfer_resolver import _context_value

    initial = campaign({"regionCode": "north", "Nested": {"Field": "value"}})
    assert _context_value("regioncode", initial, {}) == "north"
    assert _context_value("initial_context.REGIONCODE", initial, {}) == "north"
    assert _context_value("nested.field", initial, {}) is None


def test_ordinary_jinja_initial_context_fallback_is_exact_and_preserves_overrides():
    context = {"initial_context": {"firstName": "Jane"}}
    template = "{% if firstName %}{{firstName}}{% else %}missing{% endif %}"
    assert render_template(template, context) == "Jane"
    assert (
        render_template(template.replace("firstName", "firstname"), context)
        == "missing"
    )
    assert render_template(template, {**context, "firstName": None}) == "missing"


def test_namespaced_payload_does_not_expose_campaign_columns_as_bare_fields():
    context = {"initial_context": campaign({"firstName": "Jane"})}
    assert render_body_template(
        ["{{firstName}}", "{{firstname}}", "{{initial_context.firstname}}"], context
    ) == ["", "", "Jane"]
    assert (
        render_template("{% if firstname %}{{firstname}}{% endif %}", context) == "Jane"
    )
