"""Run prompt compilation and rendering outside the API or voice worker."""

import json
import os
import subprocess
import sys
from datetime import datetime
from typing import Any

from jinja2.exceptions import SecurityError

from api.utils.jinja_engine import (
    MAX_TEMPLATE_CHARS,
    _check_serializable_bounds,
    render_jinja_string,
    validate_jinja_syntax,
)
from api.utils.template_clock import frozen_template_time, template_clock


def render_isolated(
    template: str, context: dict[str, Any], *, replace_escaped_newlines: bool
) -> str:
    if len(template) > MAX_TEMPLATE_CHARS:
        raise SecurityError("Jinja template exceeds the source length limit.")
    try:
        _check_serializable_bounds(context, 262_144)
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
    template, context, newlines, frozen = json.load(sys.stdin)
    try:
        valid, _ = validate_jinja_syntax(template)
        if not valid:
            raise SecurityError("Invalid Jinja template")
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
