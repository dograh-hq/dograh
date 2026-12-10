"""Typed tool failures, so the model knows whether to fix, retry or stop.

A result that failed carries ``error`` (what to change, in plain words),
``error_kind`` and ``error_code``. Messages are written for the model and never
contain upstream response bodies, stack traces or credentials.
"""

import re

FIXABLE, TRANSIENT, FATAL = "fixable", "transient", "fatal"

_HTTP_ERROR = re.compile(r"(?:^|:\s)(\d{3}): (.+)$", re.DOTALL)
_MAX_MESSAGE = 600


def tool_error(
    message: str, *, kind: str = FIXABLE, code: str = "invalid", **extra
) -> dict:
    return {"error": message, "error_kind": kind, "error_code": code, **extra}


def is_error(result) -> bool:
    return isinstance(result, dict) and bool(result.get("error"))


def not_loaded(tool_name: str, pack_name: str, howto: str) -> dict:
    return tool_error(
        f"`{tool_name}` belongs to the `{pack_name}` toolkit, which was not "
        "loaded. It is loaded now. Read how to use it below, then call the tool "
        "again. This call did not run.",
        code="not_loaded",
        toolkit=pack_name,
        how_to=howto,
    )


def blocked(reason: str, **extra) -> dict:
    return tool_error(reason, code="blocked", **extra)


def unknown_tool(name: str, loaded_tools: list[str], specialists: str) -> dict:
    return tool_error(
        f"There is no tool named `{name}`. Use one of your tools. If the "
        "request is another specialist's job, call hand_over.",
        code="unknown_tool",
        loaded_tools=loaded_tools,
        specialists=specialists,
    )


def from_tool_failure(name: str, message: str) -> dict:
    """Classify a failure raised by an MCP tool from its public message.

    Tools signal a caller-fixable problem with an HTTP 4xx and a detail that
    says what to change; that detail is safe to show the model. Anything else is
    an internal failure whose text is not passed on.
    """
    text = (message or "").strip()
    if match := _HTTP_ERROR.search(text):
        status, detail = int(match.group(1)), match.group(2).strip()[:_MAX_MESSAGE]
        if status >= 500:
            # A server error's detail can carry internals (a stack trace, a
            # subprocess's stderr), so it is never passed on.
            return tool_error(
                "The tool failed on the server. This is not a problem with "
                "the arguments.",
                kind=TRANSIENT,
                code=f"http_{status}",
            )
        if status in {408, 429}:
            return tool_error(
                detail or "The tool is temporarily unavailable.",
                kind=TRANSIENT,
                code=f"http_{status}",
            )
        if status in {401, 403}:
            return tool_error(
                detail or "This organisation is not allowed to do that.",
                kind=FATAL,
                code=f"http_{status}",
            )
        return tool_error(detail, code=f"http_{status}")
    lowered = text.lower()
    if "validation error" in lowered or "invalid argument" in lowered:
        return tool_error(
            f"The arguments for `{name}` are not valid: {text[:_MAX_MESSAGE]}",
            code="invalid_arguments",
        )
    if "timeout" in lowered or "timed out" in lowered or "connection" in lowered:
        return tool_error(
            f"`{name}` did not respond in time. Try once more.",
            kind=TRANSIENT,
            code="timeout",
        )
    return tool_error(
        f"`{name}` failed on Dograh's side. This is not caused by the arguments. "
        "Do not retry more than once; tell the user it could not be done.",
        kind=TRANSIENT,
        code="tool_failed",
    )
