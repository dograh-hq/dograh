"""Lint rules with fix-it messages for authored workflows.

These catch what the graph validator accepts but a live call gets wrong: a
template the renderer does not understand is spoken aloud as written. Errors
block a preview; warnings are returned beside it. ``render_spoken`` shows every
greeting and transition speech as a caller would hear it.
"""

import re
from typing import Any

from api.utils.template_renderer import (
    TEMPLATE_VAR_PATTERN,
    is_builtin_variable,
    render_template,
)

_PLACEHOLDER = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_FULL = re.compile(rf"^{TEMPLATE_VAR_PATTERN}$")
_BLOCK = re.compile(r"\{%.*?%\}", re.DOTALL)
_CALL = re.compile(
    r"^(?P<name>[A-Za-z_]\w*)\s*\(\s*(?P<quote>['\"]?)(?P<value>.*?)(?P=quote)\s*\)$",
    re.DOTALL,
)
_QUOTED = re.compile(r"^(['\"])(?P<value>.*)\1$", re.DOTALL)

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
    for block in _BLOCK.findall(text):
        errors.append(
            f"`{block}` is a Jinja block, which is not supported and would be "
            "read out as written. Describe the condition in the prompt instead, "
            "or use a fallback such as `{{first_name | there}}`."
        )
    for placeholder in _PLACEHOLDER.findall(text):
        match = _FULL.match(placeholder)
        if match is None:
            errors.append(
                f"`{placeholder}` is not a supported placeholder and would be "
                "read out as written. Use `{{variable}}` or, with a fallback, "
                "`{{variable | fallback text}}`. Expressions are not supported."
            )
            continue
        variable = match.group(1).strip()
        fallback = match.group(2).strip() if match.group(2) else None
        if fallback is None or (fallback == "fallback" and match.group(3)):
            continue
        if call := _CALL.match(fallback):
            value = call.group("value").strip()
            fixed = f"{{{{{variable} | {value}}}}}" if value else f"{{{{{variable}}}}}"
            errors.append(
                f"`{placeholder}` uses Jinja filter syntax. The text after `|` "
                f"is used exactly as written when the value is missing, so this "
                f"would say “{fallback}”. Write `{fixed}`."
            )
        elif quoted := _QUOTED.match(fallback):
            warnings.append(
                f"`{placeholder}` has quotes around its fallback, and the quotes "
                f"become part of the text. Write "
                f"`{{{{{variable} | {quoted.group('value')}}}}}`."
            )
        elif fallback in {"default", "fallback"}:
            warnings.append(
                f"`{placeholder}` would say the word “{fallback}” when the value "
                f"is missing. Put the fallback text itself after `|`."
            )
    if text.count("{{") > len(_PLACEHOLDER.findall(text)):
        errors.append(
            "A `{{` is never closed with `}}`, so it would be read out as written."
        )
    return errors, warnings


def _variables(text: str) -> list[tuple[str, bool]]:
    """(variable, has a fallback) for each well-formed placeholder."""
    found = []
    for placeholder in _PLACEHOLDER.findall(text):
        if match := _FULL.match(placeholder):
            found.append((match.group(1).strip(), match.group(2) is not None))
    return found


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
            if field in spoken:
                for variable, has_fallback in _variables(text):
                    if has_fallback or is_builtin_variable(variable):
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
    for variable, _ in _variables(text):
        if is_builtin_variable(variable):
            continue
        parts = variable.split(".")
        target = context
        for part in parts[:-1]:
            target = target.setdefault(part, {})
            if not isinstance(target, dict):
                break
        else:
            target[parts[-1]] = f"[{parts[-1]}]"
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
        entry = {"where": where, "with_sample_values": text}
        if "{{" in text:
            entry["with_sample_values"] = render_template(text, _sample_context(text))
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
