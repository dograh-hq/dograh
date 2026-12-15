"""Parse completed model replies according to the caller's expected format."""

from typing import Any, Literal, overload

from .json_parser import parse_llm_json


@overload
def parse_llm_response(
    content: str | None, *, expected: Literal["text"] = "text"
) -> str: ...


@overload
def parse_llm_response(
    content: str | None, *, expected: Literal["json"], raise_on_error: bool = False
) -> dict[str, Any] | list: ...


def parse_llm_response(
    content: str | None,
    *,
    expected: Literal["text", "json"] = "text",
    raise_on_error: bool = False,
) -> str | dict[str, Any] | list:
    """Keep text verbatim, even if it contains JSON. Missing text becomes empty.

    Only JSON callers opt into recovery from markdown and surrounding prose.
    They can request a ValueError instead of the JSON parser's fallback.
    """
    if expected == "text":
        return content or ""
    if expected == "json":
        return parse_llm_json(content, raise_on_error=raise_on_error)
    raise ValueError(f"Unsupported response format: {expected}")
