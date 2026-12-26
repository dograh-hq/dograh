"""Bounded, in-memory Jinja conditionals over scalar fields from a single call."""

import json
import math
import operator
import re
from functools import lru_cache
from typing import Any

import jinja2
from jinja2 import nodes
from jinja2.exceptions import SecurityError, TemplateSyntaxError
from jinja2.sandbox import ImmutableSandboxedEnvironment
from jinja2.visitor import NodeTransformer
from loguru import logger

from api.utils.campaign_context import CampaignContext, template_value

# A plain path with an optional bare fallback has always been a Dograh placeholder.
_LEGACY_PLACEHOLDER = re.compile(
    r"\{\{\s*[\w./-]+\s*+(?:\|(?:\s*+fallback:[^{}]*+|[^{}|()]++))?\}\}"
)


def uses_jinja(text: str) -> bool:
    if "{%" in text:
        return True
    return "{{" in text and "{{" in _LEGACY_PLACEHOLDER.sub("", text)


MAX_RENDERED_PROMPT_CHARS = 65_536
_STANDARD_JINJA_FILTERS = jinja2.defaults.DEFAULT_FILTERS


def _default(value, fallback="", boolean=False):
    if value is None or isinstance(value, jinja2.Undefined) or value == "":
        return fallback
    return fallback if boolean and not value else value


@lru_cache(maxsize=1)
def get_jinja_env():
    env = ImmutableSandboxedEnvironment(
        finalize=lambda value: "" if value is None else value,
        keep_trailing_newline=False,
    )
    env.globals.clear()
    env.filters = {
        name: env.filters[name] for name in ("lower", "upper", "title", "trim")
    }
    env.filters.update(default=_default, fallback=_default, d=_default)
    return env


MAX_TEMPLATE_CHARS = 65_536
_QUOTED = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
_TEMPLATE_TAG = re.compile(
    rf"""\{{\#.*?\#\}}|\{{\{{(?:{_QUOTED}|[^"'}}]|}}(?!}}))*\}}\}}|\{{%(?:{_QUOTED}|[^"'%]|%(?!}}))*%\}}""",
    re.DOTALL,
)


def preprocess_legacy_template_with_symbols(
    template_str: str,
) -> tuple[str, dict[str, str]]:
    """Rewrite Dograh legacy template syntax into valid Jinja2 syntax and track rewritten symbol mappings.

    Returns:
        tuple[str, dict[str, str]]: (preprocessed_template, alias_to_original_map)
    """
    if len(template_str) > MAX_TEMPLATE_CHARS:
        raise SecurityError("Jinja template exceeds the source length limit.")
    if "{{" not in template_str and "{%" not in template_str:
        return template_str, {}

    if sum(template_str.count(tag) for tag in ("{{", "{%", "{#")) > 512:
        raise SecurityError("Prompt exceeds the template tag limit.")

    # 1. Handle {{ var | fallback:default_val }}
    def _replace_fallback_colon(match: re.Match[str]) -> str:
        var_expr = match.group(1).strip()
        fallback_val = match.group(2).strip()
        return f"{{{{ {var_expr} | fallback({json.dumps(fallback_val)}) }}}}"

    pattern_colon = r"^\{\{\s*([^|}\s]+)\s*\|\s*fallback:([^}]+)\s*\}\}$"

    # 2. Handle {{ var | default_val }} where default_val is not a standard Jinja filter
    def _replace_legacy_default(match: re.Match[str]) -> str:
        var_expr = match.group(1).strip()
        filter_expr = match.group(2).strip()

        # Keep existing legacy paths, including hyphens and timezone slashes.
        # Python identifiers also cover combining marks (नाम, ชื่อ) missed by
        # \w. Leave other expressions to Jinja's parser and sandbox.
        if not re.fullmatch(r"[\w./-]+", var_expr) and not all(
            part.isidentifier() for part in var_expr.split(".")
        ):
            return match.group(0)

        filter_name = filter_expr.split("(")[0].strip()
        if filter_name in _STANDARD_JINJA_FILTERS or "(" in filter_expr:
            return match.group(0)

        return f"{{{{ {var_expr} | default({json.dumps(filter_expr)}) }}}}"

    pattern_legacy_filter = r"^\{\{\s*([^\s{}|()]+)\s*\|\s*([^{}|()]+?)\s*\}\}$"

    # Preserve legacy field names containing hyphens or timezone slashes.
    alias_to_original: dict[str, str] = {}
    original_to_alias: dict[str, str] = {}
    alias_counter = 0

    def _allocate_root_alias(original: str) -> str:
        nonlocal alias_counter
        if original in original_to_alias:
            return original_to_alias[original]
        while True:
            candidate = f"dograh_h_{alias_counter}_"
            alias_counter += 1
            if candidate not in template_str and candidate not in alias_to_original:
                original_to_alias[original] = candidate
                alias_to_original[candidate] = original
                return candidate

    def rewrite_tag(match: re.Match[str]) -> str:
        tag = match.group(0)
        if tag.startswith("{#"):
            return tag
        if tag.startswith("{{"):
            tag = re.sub(pattern_colon, _replace_fallback_colon, tag)
            tag = re.sub(pattern_legacy_filter, _replace_legacy_default, tag)
        tag_content = tag[2:-2]

        def _replace_token(token_match: re.Match[str]) -> str:
            token = token_match.group(0)
            if (token.startswith('"') and token.endswith('"')) or (
                token.startswith("'") and token.endswith("'")
            ):
                return token

            is_nested = token_match.group(2) == "."
            raw_identifier = token_match.group(3)
            if is_nested:
                return f"[{json.dumps(raw_identifier)}]"
            return _allocate_root_alias(raw_identifier)

        pattern = r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|(\.)?((?:current_time_|current_weekday_)[A-Za-z0-9_/-]+|[A-Za-z_][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)+))'
        rewritten = re.sub(pattern, _replace_token, tag_content)
        return tag[:2] + rewritten + tag[-2:]

    result = _TEMPLATE_TAG.sub(rewrite_tag, template_str)

    return result, alias_to_original


_ALLOWED_NODES = (
    nodes.Template,
    nodes.TemplateData,
    nodes.Output,
    nodes.If,
    nodes.Const,
    nodes.Name,
    nodes.Getattr,
    nodes.Getitem,
    nodes.Filter,
    nodes.Compare,
    nodes.Operand,
    nodes.And,
    nodes.Or,
    nodes.Not,
    nodes.Neg,
    nodes.Pos,
)


class _CallFields(NodeTransformer):
    """Replace each static JSON path with a scalar input before Jinja compiles it."""

    def __init__(self, aliases):
        self.aliases = aliases
        self.fields = {}

    def _field(self, node):
        path = []
        while isinstance(node, (nodes.Getattr, nodes.Getitem)):
            if isinstance(node, nodes.Getattr):
                key = node.attr
            elif isinstance(node.arg, nodes.Const) and type(node.arg.value) in (
                str,
                int,
            ):
                key = node.arg.value
            else:
                raise SecurityError("Use a literal field name or list index.")
            if isinstance(key, str) and key.startswith("_"):
                raise SecurityError(f"Private field {key} is not permitted.")
            path.append(key)
            node = node.node
        if not isinstance(node, nodes.Name):
            raise SecurityError("Use a field from the call context.")
        path.append(self.aliases.get(node.name, node.name))
        if path[-1].startswith("_"):
            raise SecurityError("Private fields are not permitted.")
        field = self.fields.setdefault(
            tuple(reversed(path)), f"field_{len(self.fields)}"
        )
        return nodes.Name(field, "load").set_lineno(node.lineno)

    visit_Name = visit_Getattr = visit_Getitem = _field


@lru_cache(maxsize=128)
def _compile(text):
    source, aliases = preprocess_legacy_template_with_symbols(text)
    env = get_jinja_env()
    tree = env.parse(source)
    pending = [(tree, 0)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if count > 512 or depth > 32:
            raise SecurityError("Prompt exceeds the expression complexity limit.")
        if isinstance(node, nodes.Getattr) and node.attr.startswith("_"):
            raise SecurityError(f"Private field {node.attr} is not permitted.")
        if type(node) not in _ALLOWED_NODES:
            raise SecurityError(f"{type(node).__name__} is not permitted in prompts.")
        if isinstance(node, (nodes.Neg, nodes.Pos)) and not (
            isinstance(node.node, nodes.Const) and type(node.node.value) in (int, float)
        ):
            raise SecurityError("Unary signs are only supported on numeric literals.")
        if isinstance(node, nodes.Operand) and node.op not in (
            "eq",
            "ne",
            "gt",
            "gteq",
            "lt",
            "lteq",
        ):
            raise SecurityError("Only scalar comparisons are supported.")
        if isinstance(node, nodes.Filter):
            max_args = 2 if node.name in ("default", "fallback", "d") else 0
            if (
                node.name not in env.filters
                or len(node.args) > max_args
                or node.kwargs
                or node.dyn_args
                or node.dyn_kwargs
                or any(not isinstance(arg, nodes.Const) for arg in node.args)
            ):
                raise SecurityError(
                    f"Unsupported prompt filter or arguments: {node.name}."
                )
        pending.extend((child, depth + 1) for child in node.iter_child_nodes())
    fields = _CallFields(aliases)
    return env.from_string(fields.visit(tree)), fields.fields


def validate_jinja_syntax(template_str: str) -> tuple[bool, str | None]:
    try:
        _compile(template_str)
    except TemplateSyntaxError as exc:
        return False, f"Line {exc.lineno}: {exc.message}"
    except (
        ValueError,
        SecurityError,
        RecursionError,
        OverflowError,
        SyntaxError,
    ) as exc:
        return False, str(exc)
    return True, None


class _Missing(jinja2.Undefined):
    """Missing scalar fields select the false branch in ordered comparisons."""

    def __lt__(self, other):
        return False

    __le__ = __gt__ = __ge__ = __lt__


class _Text(str):
    """Text compared with a number uses its numeric value, as campaign CSV values are text.

    Text that is not a number selects the false branch, like a missing field.
    """

    def _compare(self, other, op):
        if type(other) not in (int, float):
            return op(str(self), other)
        try:
            # Whole numbers stay exact; a float cannot tell apart values past 2**53.
            number = int(self)
        except ValueError:
            # Decimals, exponents, and whole numbers past Python's int digit limit.
            try:
                number = float(self)
            except ValueError:
                return False
            if not math.isfinite(number):
                return False
        return op(number, other)

    def __lt__(self, other):
        return self._compare(other, operator.lt)

    def __le__(self, other):
        return self._compare(other, operator.le)

    def __gt__(self, other):
        return self._compare(other, operator.gt)

    def __ge__(self, other):
        return self._compare(other, operator.ge)


def _read_field(path, context, initial, timezone):
    from api.utils.template_renderer import (
        _resolve_builtin_variable,
        is_builtin_variable,
    )

    root, *keys = path
    if is_builtin_variable(root):
        value = _resolve_builtin_variable(root, timezone)
    elif root == "initial_context":
        value = initial
    elif root in context:
        value = context[root]
    elif type(initial) is CampaignContext:
        value = template_value(initial, root)
    else:
        value = initial.get(root)
    for key in keys:
        if type(value) is CampaignContext and type(key) is str:
            value = template_value(value, key)
        elif type(value) is dict and type(key) is str:
            value = value.get(key)
        elif type(value) is list and type(key) is int and 0 <= key < len(value):
            value = value[key]
        else:
            return _Missing()
    if value is None:
        return _Missing()
    if type(value) in (bool, float):
        return value
    if type(value) is int and value.bit_length() <= 4096:
        return value
    if type(value) is str and len(value) <= MAX_RENDERED_PROMPT_CHARS:
        return _Text(value)
    return _Missing()


def render_jinja_string(
    template_str: str,
    context: dict[str, Any] | None = None,
    *,
    replace_escaped_newlines: bool = True,
) -> str:
    from api.utils.template_renderer import _extract_timezone_from_template

    try:
        template, fields = _compile(template_str)
        context = context if type(context) in (dict, CampaignContext) else {}
        initial = context.get("initial_context")
        if type(initial) not in (dict, CampaignContext):
            initial = context
        timezone = _extract_timezone_from_template(template_str)
        values = {
            name: _read_field(path, context, initial, timezone)
            for path, name in fields.items()
        }
        chunks = []
        length = 0
        for chunk in template.generate(values):
            length += len(chunk)
            if length > MAX_RENDERED_PROMPT_CHARS:
                raise SecurityError("Rendered prompt exceeds the size limit.")
            chunks.append(chunk)
        result = "".join(chunks)
        return result.replace("\\n", "\n") if replace_escaped_newlines else result
    except (
        jinja2.TemplateError,
        TypeError,
        ValueError,
        RecursionError,
        OverflowError,
        SyntaxError,
        KeyError,
    ) as exc:
        logger.warning("Prompt rendering failed ({})", type(exc).__name__)
        return ""
