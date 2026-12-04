"""Run prompt compilation and rendering outside the API or voice worker."""

import json
import os
import subprocess
import sys
from datetime import datetime
from typing import Any

from jinja2 import nodes
from jinja2.exceptions import SecurityError

from api.utils.jinja_engine import (
    MAX_TEMPLATE_CHARS,
    _check_serializable_bounds,
    get_jinja_env,
    preprocess_legacy_template_with_symbols,
    render_jinja_string,
    validate_jinja_syntax,
)
from api.utils.jinja_scope import visit_scoped_children
from api.utils.template_clock import frozen_template_time, template_clock


def _referenced_paths(template: str) -> list[list[str]]:
    """Collect static dictionary lookups inside the resource-limited child.

    Dynamic lookups and filters retain their entire input value.
    """
    source, aliases = preprocess_legacy_template_with_symbols(template)
    tree = get_jinja_env().parse(source)
    paths = []

    def visit(node: nodes.Node, local: set[str], suffix: tuple[str, ...] = ()) -> None:
        if isinstance(node, nodes.Getattr):
            visit(
                node.node,
                local,
                () if hasattr(dict, node.attr) else (node.attr, *suffix),
            )
        elif (
            isinstance(node, nodes.Getitem)
            and isinstance(node.arg, nodes.Const)
            and isinstance(node.arg.value, str)
        ):
            visit(node.node, local, (node.arg.value, *suffix))
        elif (
            isinstance(node, nodes.Name)
            and node.ctx == "load"
            and node.name not in local
        ):
            name = aliases.get(node.name, node.name)
            paths.append([name, *suffix])
        else:
            visit_scoped_children(node, local, visit)

    visit(tree, set())
    return paths


def _project_context(context: dict, paths: list[list[str]]) -> dict:
    # Match the renderer's flat/nested initial_context aliases and shadowing.
    initial = context.get("initial_context")
    if not isinstance(initial, dict):
        initial = context
    # Dograh tries numeric subtraction only when an exact hyphenated key is absent.
    operands = set()
    for root, *_ in paths:
        if root in context or root in initial or root.count("-") != 1:
            continue
        left, right = root.split("-")
        for operand in (left, right):
            if isinstance(context.get(operand, initial.get(operand)), (int, float)):
                operands.add(operand)
    # A leaf means the template consumes that entire value, even when another
    # expression reads just one of its fields.
    selection = dict.fromkeys(operands)
    for path in paths:
        branch = selection
        for key in path[:-1]:
            branch = branch.setdefault(key, {})
            if branch is None:
                break
        if branch is not None:
            branch[path[-1]] = None

    def project(value, fields):
        if fields is None or not isinstance(value, dict):
            return value
        return {
            k: project(value[k], nested) for k, nested in fields.items() if k in value
        }

    result = {}
    for key, fields in selection.items():
        if key == "initial_context":
            result[key] = project(initial, fields)
        elif key in context:
            result[key] = project(context[key], fields)
        elif key in initial:
            result[key] = project(initial[key], fields)
    return result


def render_isolated(
    template: str, context: dict[str, Any], *, replace_escaped_newlines: bool
) -> str:
    if len(template) > MAX_TEMPLATE_CHARS:
        raise SecurityError("Jinja template exceeds the source length limit.")
    try:
        _check_serializable_bounds(context, 262_144)
    except OverflowError:
        paths = _run_worker(json.dumps(template))
        context = _project_context(context, paths)
        try:
            _check_serializable_bounds(context, 262_144)
        except OverflowError as exc:
            raise SecurityError("Jinja requires a bounded JSON call context.") from exc
    try:
        frozen = frozen_template_time()
        request = json.dumps(
            [
                template,
                context,
                replace_escaped_newlines,
                frozen.isoformat() if frozen else None,
            ]
        )
    except (ValueError, TypeError, OverflowError) as exc:
        raise SecurityError("Jinja requires a bounded JSON call context.") from exc
    return _run_worker(request)


def _run_worker(request: str):
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "api.utils.jinja_worker"],
            input=request,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            env={
                k: v
                for k, v in os.environ.items()
                if k in {"PATH", "PYTHONPATH", "SYSTEMROOT", "LANG", "TZ"}
            },
        )
    except OSError as exc:
        raise SecurityError("Unable to start the Jinja renderer.") from exc
    except subprocess.TimeoutExpired as exc:
        raise SecurityError("Jinja rendering exceeded its time budget.") from exc
    if proc.returncode != 0:
        raise SecurityError("Jinja rendering stopped at its resource limit.")
    result, error = json.loads(proc.stdout)
    if error == "blocked":
        raise SecurityError("Jinja rendering was blocked.")
    if error:
        raise ValueError("Unable to render this Jinja expression.")
    return result


def main() -> None:
    # Apply limits only in this disposable process. Linux is the deployment OS.
    if sys.platform.startswith("linux"):
        import resource

        for kind, ceiling in (
            (resource.RLIMIT_AS, 256 * 1024**2),
            (resource.RLIMIT_CPU, 1),
        ):
            _, hard = resource.getrlimit(kind)
            limit = ceiling if hard == resource.RLIM_INFINITY else min(ceiling, hard)
            resource.setrlimit(kind, (limit, limit))
    request = json.load(sys.stdin)
    try:
        template = request if isinstance(request, str) else request[0]
        valid, _ = validate_jinja_syntax(template)
        if not valid:
            raise SecurityError("Invalid Jinja template")
        if isinstance(request, str):
            json.dump([_referenced_paths(template), None], sys.stdout)
            return
        _, context, newlines, frozen = request
        with template_clock(datetime.fromisoformat(frozen) if frozen else None):
            result = render_jinja_string(
                template,
                context,
                replace_escaped_newlines=newlines,
                raise_on_error=True,
            )
        reply = [result, None]
    except (SecurityError, OverflowError, MemoryError, RecursionError):
        reply = ["", "blocked"]
    except Exception:
        reply = ["", "invalid"]
    json.dump(reply, sys.stdout)


if __name__ == "__main__":
    main()
