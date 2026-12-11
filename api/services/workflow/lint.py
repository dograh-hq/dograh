"""Lint rules with fix-it messages for authored workflows.

These catch what the graph validator accepts but a live call gets wrong: a
template the renderer cannot render is spoken aloud as written. Errors block a
preview; warnings are returned beside it. ``render_spoken`` shows every greeting
and transition speech as a caller would hear it.
"""

import re
from typing import Any

from api.services.workflow.workflow_graph import extract_template_variables
from api.utils.jinja_engine import uses_jinja, validate_jinja_syntax
from api.utils.template_renderer import (
    TEMPLATE_VAR_PATTERN,
    is_builtin_variable,
    render_template,
)

_PLACEHOLDER = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_FULL = re.compile(rf"^{TEMPLATE_VAR_PATTERN}$")
_QUOTED = re.compile(r"^(['\"])(?P<value>.*)\1$", re.DOTALL)
# A filter that changes a value's case or spacing and supplies no fallback.
_NO_FALLBACK_FILTER = re.compile(r"^(upper|lower|title|trim)\s*\(\s*\)$")
# On its own after `|`, without parentheses, a filter's name is fallback text.
_FILTER_NAMES = {"default", "d", "fallback", "upper", "lower", "title", "trim"}

_SUPPORTED = (
    "Supported: `{{variable}}`; a fallback as `{{variable | fallback text}}` or "
    "`{{variable | default('fallback text')}}`; `{% if %}`, `{% elif %}`, "
    "`{% else %}` and `{% endif %}` with comparisons and `and`, `or`, `not`; "
    "and the filters `default`, `fallback`, `upper`, `lower`, `title` and "
    "`trim`. Loops, assignments, arithmetic and function calls are not."
)

# Text in these fields is spoken exactly as rendered, with no model in between.
_SPOKEN_NODE_FIELDS = ("greeting",)
_SPOKEN_EDGE_FIELDS = ("transition_speech",)
_CONVERSATION_NODES = {"startCall", "agentNode", "endCall"}


def _strings(value: Any, path: str = ""):
    """Every string in a node's or edge's data, with a readable field path."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _strings(item, f"{path}[{index}]")


def _where(kind: str, name: str, field: str) -> str:
    return f'{field} of {kind} "{name}"'


def _issue(kind: str, item_id: str, name: str, field: str, message: str) -> dict:
    return {
        "kind": kind,
        "id": item_id,
        "field": field,
        "message": f"{_where(kind, name, field)}: {message}",
    }


def _check_template(text: str) -> tuple[list[str], list[str]]:
    """Errors and warnings for one string's template syntax."""
    errors: list[str] = []
    warnings: list[str] = []
    jinja = uses_jinja(text)
    if jinja:
        valid, reason = validate_jinja_syntax(text)
        if not valid:
            # The renderer falls back to plain placeholders for text it cannot
            # compile, so everything else in it reaches the caller untouched.
            detail = (reason or "invalid template").rstrip(".")
            errors.append(
                f"This is not a template Dograh can render ({detail}), so it "
                f"would be read out as written. {_SUPPORTED}"
            )
            return errors, warnings
    for placeholder in _PLACEHOLDER.findall(text):
        match = _FULL.match(placeholder)
        if match is None or not match.group(2):
            continue
        variable = match.group(1).strip()
        fallback = match.group(2).strip()
        if fallback == "fallback" and match.group(3):
            # The older `fallback:text` form: the text after the colon is used.
            fallback = match.group(3).strip()
        elif fallback == "fallback" and not jinja:
            # With nothing after it the renderer says the variable's own name.
            warnings.append(
                f"`{placeholder}` would say “{variable.title()}” when the value "
                f"is missing. Put the fallback text itself after `|`."
            )
            continue
        if quoted := _QUOTED.match(fallback):
            warnings.append(
                f"`{placeholder}` has quotes around its fallback, and the quotes "
                f"become part of the text. Write "
                f"`{{{{{variable} | {quoted.group('value')}}}}}`."
            )
        elif not jinja and not match.group(3) and fallback in _FILTER_NAMES:
            warnings.append(
                f"`{placeholder}` would say the word “{fallback}” when the value "
                f"is missing. Put the fallback text itself after `|`, or add "
                f"parentheses to use it as a filter: "
                f"`{{{{{variable} | {fallback}()}}}}`."
            )
    return errors, warnings


def _variables(text: str) -> list[tuple[str, bool]]:
    """(variable, has a fallback) for each `{{variable}}` placeholder."""
    found = []
    for placeholder in _PLACEHOLDER.findall(text):
        if match := _FULL.match(placeholder):
            filter_text = (match.group(2) or "").strip()
            has_fallback = bool(filter_text) and not _NO_FALLBACK_FILTER.match(
                filter_text
            )
            found.append((match.group(1).strip(), has_fallback))
    return found


_MISSING = "\ufffcmissing\ufffc"


def _spoken_when_missing(text: str, variable: str) -> bool:
    """Whether a bare `{{variable}}` is still reached when no value is supplied.

    `{% if first_name %}Hi {{first_name}}{% endif %}` never reaches it;
    `{% if vip %}Hi {{first_name}}{% endif %}` does. Every other variable is
    given a sample value, so only this one's absence decides the branch.
    """
    marked = re.sub(r"\{\{\s*" + re.escape(variable) + r"\s*\}\}", _MISSING, text)
    context = _sample_context(text)
    *parents, leaf = variable.split(".")
    target = context
    for part in parents:
        target = target.get(part) if isinstance(target, dict) else None
    if isinstance(target, dict):
        target.pop(leaf, None)
    return _MISSING in str(render_template(marked, context))


def _nodes(payload: dict):
    for node in payload.get("nodes", []):
        data = node.get("data") or {}
        yield node, data, str(data.get("name") or node.get("id"))


def _edges(payload: dict):
    names = {
        str(node.get("id")): str((node.get("data") or {}).get("name") or node.get("id"))
        for node in payload.get("nodes", [])
    }
    for edge in payload.get("edges", []):
        data = edge.get("data") or {}
        label = data.get("label") or (
            f"{names.get(str(edge.get('source')), edge.get('source'))} → "
            f"{names.get(str(edge.get('target')), edge.get('target'))}"
        )
        yield edge, data, str(label)


def lint_workflow(payload: dict) -> tuple[list[dict], list[dict]]:
    """Return (errors, warnings) for a parsed workflow definition."""
    errors: list[dict] = []
    warnings: list[dict] = []

    def check(kind: str, item_id: str, name: str, data: dict, spoken: tuple[str, ...]):
        for field, text in _strings(data):
            if "{{" not in text and "{%" not in text:
                continue
            found_errors, found_warnings = _check_template(text)
            errors.extend(_issue(kind, item_id, name, field, m) for m in found_errors)
            warnings.extend(
                _issue(kind, item_id, name, field, m) for m in found_warnings
            )
            if field in spoken and not found_errors:
                for variable, has_fallback in _variables(text):
                    if has_fallback or is_builtin_variable(variable):
                        continue
                    # A condition around the value can be its fallback.
                    if "{%" in text and not _spoken_when_missing(text, variable):
                        continue
                    warnings.append(
                        _issue(
                            kind,
                            item_id,
                            name,
                            field,
                            f"`{{{{{variable}}}}}` has no fallback. This text is "
                            "spoken as written, so a call that does not supply "
                            f"`{variable}` leaves a gap. Add a fallback after `|`: "
                            f"`{{{{{variable} | words to say instead}}}}`.",
                        )
                    )

    for node, data, name in _nodes(payload):
        spoken = (
            _SPOKEN_NODE_FIELDS
            if (data.get("greeting_type") or "text") == "text"
            else ()
        )
        check("node", str(node.get("id")), name, data, spoken)
    for edge, data, name in _edges(payload):
        check("edge", str(edge.get("id")), name, data, _SPOKEN_EDGE_FIELDS)

    warnings.extend(_unreachable(payload))
    return errors, warnings


def _unreachable(payload: dict) -> list[dict]:
    """Conversation steps no path from the start can reach."""
    nodes = {str(node.get("id")): node for node in payload.get("nodes", [])}
    starts = [
        node_id for node_id, node in nodes.items() if node.get("type") == "startCall"
    ]
    if not starts:
        return []
    outgoing: dict[str, list[str]] = {}
    for edge in payload.get("edges", []):
        outgoing.setdefault(str(edge.get("source")), []).append(str(edge.get("target")))
    seen = set(starts)
    queue = list(starts)
    while queue:
        for target in outgoing.get(queue.pop(), []):
            if target not in seen:
                seen.add(target)
                queue.append(target)
    return [
        {
            "kind": "node",
            "id": node_id,
            "field": "",
            "message": (
                f'Step "{(node.get("data") or {}).get("name") or node_id}" cannot '
                "be reached from the start of the call. Connect it with an edge "
                "or remove it."
            ),
        }
        for node_id, node in nodes.items()
        if node.get("type") in _CONVERSATION_NODES and node_id not in seen
    ]


def _sample_context(text: str) -> dict:
    """A value for every variable, so the rendered text shows where each lands."""
    context: dict = {}
    # Placeholders give the full path; the parser adds names that appear only
    # in a condition, such as `{% if first_name %}`.
    paths = [variable for variable, _ in _variables(text)]
    paths += sorted(extract_template_variables(text) - set(paths))
    for variable in paths:
        if is_builtin_variable(variable):
            continue
        parts = variable.split(".")
        target = context
        for part in parts[:-1]:
            target = target.setdefault(part, {})
            if not isinstance(target, dict):
                break
        else:
            target.setdefault(parts[-1], f"[{parts[-1]}]")
    return context


def render_spoken(payload: dict) -> list[dict]:
    """Each greeting and transition speech, with sample values and with none.

    The second rendering is what a caller hears when the call supplies nothing,
    which is where a wrong fallback shows.
    """
    rendered = []

    def add(where: str, text: str):
        if not text or not text.strip():
            return
        if "{{" not in text and "{%" not in text:
            rendered.append({"where": where, "with_sample_values": text})
            return
        entry = {"where": where}
        sample = render_template(text, _sample_context(text))
        # A stand-in cannot satisfy a condition that compares a value, such as
        # `{% if visits > 3 %}`, so an empty rendering there says nothing.
        if sample or "{%" not in text:
            entry["with_sample_values"] = sample
        entry["with_values_missing"] = render_template(text, {})
        rendered.append(entry)

    for _, data, name in _nodes(payload):
        if (data.get("greeting_type") or "text") == "text":
            add(_where("node", name, "greeting"), data.get("greeting") or "")
    for _, data, name in _edges(payload):
        add(
            _where("edge", name, "transition_speech"),
            data.get("transition_speech") or "",
        )
    return rendered
