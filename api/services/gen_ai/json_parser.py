"""Robust JSON parser for handling common LLM output mistakes."""

from __future__ import annotations

import json
import re
from typing import Any


def parse_llm_json(
    raw_content: str | None, *, raise_on_error: bool = False
) -> dict[str, Any] | list:
    """Parse JSON from LLM output, handling common formatting issues.

    Handles the following common LLM mistakes:
    1. JSON wrapped in markdown code blocks (```json ... ``` or ``` ... ```)
    2. Extra whitespace or newlines around JSON
    3. Text before/after the JSON object or array

    Args:
        raw_content: The raw string output from the LLM.
        raise_on_error: Raise ValueError instead of returning a fallback value.

    Returns:
        Parsed JSON as a dictionary or list. When raise_on_error is False,
        empty input returns {} and unparseable input returns {"raw": raw_content}.

    Raises:
        ValueError: If raise_on_error is True and the input is empty or cannot
            be parsed as a JSON object or array.
    """
    if not raw_content or not raw_content.strip():
        if raise_on_error:
            raise ValueError("Empty JSON response")
        return {}

    content = raw_content.strip()

    # Attempt 1: Direct parse (ideal case)
    parsed = _try_parse_json(content)
    if parsed is not None:
        return parsed

    # Attempt 2: Remove markdown code block wrappers
    # Matches ```json ... ``` or ``` ... ```
    code_block_pattern = r"```(?:json)?\s*([\s\S]*?)\s*```"
    code_block_match = re.search(code_block_pattern, content)
    if code_block_match:
        extracted = code_block_match.group(1).strip()
        parsed = _try_parse_json(extracted)
        if parsed is not None:
            return parsed

    found_object = _find_json_object(content)
    if found_object is not None:
        object_start, parsed_object = found_object
        # An object inside a valid array is an element of the response.
        array_start = content.find("[")
        if 0 <= array_start < object_start:
            parsed = _extract_json_array(content, encloses=object_start)
            if parsed is not None:
                return parsed
        return parsed_object

    parsed = _extract_json_array(content)
    if parsed is not None:
        return parsed

    # All attempts failed - return raw content
    if raise_on_error:
        raise ValueError("No JSON object or array in response")
    return {"raw": raw_content}


def _try_parse_json(content: str) -> dict[str, Any] | list | None:
    """Attempt to parse JSON, returning None on failure."""
    try:
        result = json.loads(content)
        if isinstance(result, (dict, list)):
            return result
        return None
    except json.JSONDecodeError:
        return None


def _extract_json_object(content: str) -> dict[str, Any] | None:
    """Extract the first valid JSON object from text by finding matching braces."""
    found = _find_json_object(content)
    return found[1] if found is not None else None


# A brace that can open a JSON object: an empty object or a quoted key follows.
_OBJECT_OPENING = re.compile(r'\{\s*["}]')


def _find_json_object(content: str) -> tuple[int, dict[str, Any]] | None:
    """Return the start index and value of the first valid JSON object.

    A brace that cannot open an object (``{name}``, ``{{customer_name}}`` or a
    stray ``{`` in prose) is skipped, even when the real object sits inside its
    span. A brace that opens a malformed object is skipped past its matching
    ``}``; one that is never closed (a truncated response) ends the search, so
    a fragment of it is not returned as the whole object.
    """
    start = content.find("{")
    while start != -1:
        if not _OBJECT_OPENING.match(content, start):
            start = content.find("{", start + 1)
            continue

        end = _matching_brace(content, start)
        if end == -1:
            return None

        # Parse only this span, so a failure costs no more than the span.
        parsed = _try_parse_json(content[start : end + 1])
        if isinstance(parsed, dict):
            return start, parsed
        start = content.find("{", end + 1)

    return None


def _matching_brace(content: str, start: int) -> int:
    """Return the index of the ``}`` closing the ``{`` at start, or -1."""
    depth = 0
    in_string = False
    escape_next = False

    for i in range(start, len(content)):
        char = content[i]
        if escape_next:
            escape_next = False
            continue

        if char == "\\":
            escape_next = True
            continue

        if char == '"':
            in_string = not in_string
            continue

        if in_string:
            continue

        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i

    return -1


def _extract_json_array(content: str, *, encloses: int | None = None) -> list | None:
    """Extract the first valid JSON array, optionally requiring it to enclose an index."""
    start = content.find("[")
    if start == -1:
        return None

    depth = 0
    in_string = False
    escape_next = False

    for i in range(start, len(content)):
        char = content[i]
        if depth == 0:
            if encloses is not None and i >= encloses:
                break
            if char == "[":
                start = i
                depth = 1
            continue

        if escape_next:
            escape_next = False
            continue

        if char == "\\":
            escape_next = True
            continue

        if char == '"' and not escape_next:
            in_string = not in_string
            continue

        if in_string:
            continue

        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0 and (encloses is None or encloses < i):
                parsed = _try_parse_json(content[start : i + 1])
                if isinstance(parsed, list):
                    return parsed

    return None
