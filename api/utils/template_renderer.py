"""Template rendering utility with support for nested JSON paths."""

import json
import re
from functools import lru_cache
from typing import Any, Callable, Dict, Optional, Union
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from loguru import logger

from api.utils.campaign_context import CampaignContext, template_value
from api.utils.jinja_engine import (
    render_jinja_string,
    uses_jinja,
    validate_jinja_syntax,
)
from api.utils.template_clock import template_clock as template_clock
from api.utils.template_clock import template_now
from api.utils.url_security import (
    Destination,
    has_templated_host,
    hosted,
    is_plain_rendered_host,
    parse_destination,
    template_authority,
)

# Regex for matching {{ variable }} template placeholders.
# Captures: group(1) = variable path, group(2) = filter name, group(3) = filter value.
TEMPLATE_VAR_PATTERN = r"\{\{\s*([^|\s}]+)(?:\s*\|\s*([^:}]+)(?::([^}]+))?)?\s*\}\}"

_CURRENT_TIME_PREFIX = "current_time"
_CURRENT_WEEKDAY_PREFIX = "current_weekday"
_INITIAL_CONTEXT_PREFIX = "initial_context."


def get_nested_value(obj: Any, path: str) -> Any:
    """
    Get a nested value from a dictionary using dot notation.

    Args:
        obj: The object to traverse (dict or any)
        path: Dot-separated path (e.g., "a.b.c")

    Returns:
        The value at the path, or None if not found

    Examples:
        get_nested_value({"a": {"b": 1}}, "a.b") -> 1
        get_nested_value({"a": {"b": {"c": 2}}}, "a.b.c") -> 2
        get_nested_value({"a": 1}, "a.b") -> None
    """
    if not path:
        return obj

    keys = path.split(".")
    current = obj

    for depth, key in enumerate(keys):
        if isinstance(current, dict):
            if depth == 0 or type(current) is CampaignContext:
                current = template_value(current, key)
            else:
                current = current.get(key)
        else:
            return None

        if current is None:
            return None

    return current


def json_text(value: Union[dict, list]) -> str:
    """Serialize a list or object as readable text that can be encoded as UTF-8.

    An unpaired surrogate, e.g. half of an emoji cut by the caller, stays escaped.
    """
    text = json.dumps(value, ensure_ascii=False)
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def render_template(
    template: Union[str, dict, list, None],
    context: Dict[str, Any],
) -> Union[str, dict, list, None]:  # noqa: C901 – complex but self-contained
    """
    Render a template with variable substitution supporting nested paths.

    Supports:
    - String templates: "Hello {{name}}"
    - JSON templates: {"key": "{{value}}"}
    - Nested paths: "{{initial_context.phone_number}}"
    - Deep nesting: "{{gathered_context.customer.address.city}}"
    - Fallback: "{{name | fallback:Unknown}}"

    Args:
        template: String, dict, list, or None with {{variable}} placeholders
        context: Dict containing all available variables

    Returns:
        Rendered template with variables replaced
    """
    if template is None:
        return None

    # Handle dict templates recursively
    if isinstance(template, dict):
        return {
            _render_string(str(k), context)
            if isinstance(k, str)
            else k: render_template(v, context)
            for k, v in template.items()
        }

    # Handle list templates recursively
    if isinstance(template, list):
        return [render_template(item, context) for item in template]

    # Handle non-string types (int, float, bool, etc.)
    if not isinstance(template, str):
        return template

    return _render_string(template, context)


def _extract_timezone_from_template(template_str: str) -> Optional[str]:
    """Extract the timezone from a ``current_time_<TZ>`` or ``current_weekday_<TZ>`` variable.

    Returns the first IANA timezone found, or None.
    """
    pattern = (
        r"\{\{\s*(?:"
        + re.escape(_CURRENT_TIME_PREFIX)
        + r"|"
        + re.escape(_CURRENT_WEEKDAY_PREFIX)
        + r")_([^|\s}]+)"
    )
    match = re.search(pattern, template_str)
    return match.group(1).strip() if match else None


def is_builtin_variable(variable_path: str) -> bool:
    """Whether the renderer supplies this variable itself.

    Callers that ask a caller for values -- a campaign validating that its
    contact file carries every variable a workflow uses, say -- must not
    demand these, because nothing outside could provide them: they are
    computed from the clock at render time.
    """
    return variable_path in (
        _CURRENT_TIME_PREFIX,
        _CURRENT_WEEKDAY_PREFIX,
    ) or variable_path.startswith(
        (f"{_CURRENT_TIME_PREFIX}_", f"{_CURRENT_WEEKDAY_PREFIX}_")
    )


def _resolve_builtin_variable(
    variable_path: str, default_tz: Optional[str] = None
) -> Optional[str]:
    """Resolve built-in template variables that are available in all contexts.

    Supported variables:
        - ``current_time`` – current time in UTC
        - ``current_time_<TIMEZONE>`` – current time in the given IANA timezone
        - ``current_weekday`` – current weekday name (uses *default_tz* if set, else UTC)
        - ``current_weekday_<TIMEZONE>`` – current weekday name in the given timezone

    Args:
        variable_path: The template variable name to resolve.
        default_tz: Fallback timezone for ``current_weekday`` when no explicit
            timezone suffix is provided (typically inferred from a
            ``current_time_<TZ>`` variable in the same template).

    Returns:
        The resolved string value, or None if *variable_path* is not a
        recognised built-in.
    """
    if variable_path == _CURRENT_TIME_PREFIX:
        tz = ZoneInfo(default_tz) if default_tz else ZoneInfo("UTC")
        return template_now(tz).strftime("%Y-%m-%d %H:%M:%S %Z")

    if variable_path.startswith(_CURRENT_TIME_PREFIX + "_"):
        timezone = variable_path[len(_CURRENT_TIME_PREFIX) + 1 :]
        try:
            return template_now(ZoneInfo(timezone)).strftime("%Y-%m-%d %H:%M:%S %Z")
        except Exception:
            logger.warning(f"Invalid timezone in template variable: {timezone}")
            return None

    if variable_path == _CURRENT_WEEKDAY_PREFIX:
        tz = ZoneInfo(default_tz) if default_tz else ZoneInfo("UTC")
        return template_now(tz).strftime("%A")

    if variable_path.startswith(_CURRENT_WEEKDAY_PREFIX + "_"):
        timezone = variable_path[len(_CURRENT_WEEKDAY_PREFIX) + 1 :]
        try:
            return template_now(ZoneInfo(timezone)).strftime("%A")
        except Exception:
            logger.warning(f"Invalid timezone in template variable: {timezone}")
            return None

    return None


def _resolve_template_value(
    variable_path: str,
    filter_name: Optional[str],
    filter_value: Optional[str],
    context: Dict[str, Any],
    default_tz: Optional[str],
) -> Any:
    """Resolve one parsed template variable using the shared template semantics."""

    builtin_value = _resolve_builtin_variable(variable_path, default_tz)
    if builtin_value is not None:
        return builtin_value

    # Prompts commonly reference initial_context.<key>, while some runtime
    # callers pass the initial context itself as the render context.
    value = get_nested_value(context, variable_path)
    if value is None and variable_path.startswith(_INITIAL_CONTEXT_PREFIX):
        value = get_nested_value(context, variable_path[len(_INITIAL_CONTEXT_PREFIX) :])

    # Apply fallback: new syntax {{var | default}} or legacy
    # {{var | fallback:default}}.
    if filter_name is not None and value in (None, ""):
        if filter_name == "fallback":
            return filter_value if filter_value is not None else variable_path.title()
        return filter_name

    return value


@lru_cache(maxsize=256)
def _warn_legacy_fallback(template_str: str) -> None:
    """Warn once per template: prompts re-render on every turn of a call."""
    logger.warning("Template is not valid Jinja; rendering legacy placeholders")


def _render_string(
    template_str: str,
    context: Dict[str, Any],
    *,
    value_formatter: Optional[Callable[[str, Any, Optional[str]], str]] = None,
    replace_escaped_newlines: bool = True,
    default_tz: Optional[str] = None,
) -> str:
    """
    Render a string template with variable substitution.

    Args:
        template_str: String with {{variable}} placeholders
        context: Dict containing all available variables
        default_tz: Timezone for ``{{current_weekday}}``; inferred from a
            ``{{current_time_<TZ>}}`` in ``template_str`` when not given.

    Returns:
        Rendered string with variables replaced
    """
    if not template_str:
        return template_str

    if value_formatter is None and uses_jinja(template_str):
        # Text saved before Jinja support can look like Jinja (a typo'd brace,
        # a fallback with parentheses) without being valid Jinja. Keep rendering
        # it as it always rendered, rather than blanking the whole prompt.
        if validate_jinja_syntax(template_str)[0]:
            return render_jinja_string(
                template_str,
                context,
                replace_escaped_newlines=replace_escaped_newlines,
            )
        _warn_legacy_fallback(template_str)

    # Pre-scan for a current_time_<TZ> variable so that {{current_weekday}}
    # can inherit the same timezone instead of defaulting to UTC.
    if default_tz is None:
        default_tz = _extract_timezone_from_template(template_str)

    def _replace(match: re.Match[str]) -> str:  # type: ignore[type-arg]
        variable_path = match.group(1).strip()
        filter_name = match.group(2).strip() if match.group(2) else None
        filter_value = match.group(3).strip() if match.group(3) else None

        value = _resolve_template_value(
            variable_path,
            filter_name,
            filter_value,
            context,
            default_tz,
        )

        if value_formatter is not None:
            return value_formatter(variable_path, value, filter_name)

        # Convert to string for substitution
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return json_text(value)
        return str(value)

    # Replace template variables
    result = re.sub(TEMPLATE_VAR_PATTERN, _replace, template_str)

    # Handle line breaks (convert literal \n to actual newlines)
    if replace_escaped_newlines:
        result = result.replace("\\n", "\n")

    return result


# A string that is exactly one placeholder, e.g. "{{customer.age}}".
_FULL_PLACEHOLDER = re.compile(rf"^{TEMPLATE_VAR_PATTERN}$")


def render_body_template(template: Any, context: Dict[str, Any]) -> Any:
    """Render a JSON template while preserving whole-placeholder value types.

    A string that is a single placeholder resolving to a non-string value
    (number, boolean, object, list) keeps that type. Everything else renders
    as text through :func:`render_template`, so missing variables render as
    empty strings.
    """
    if isinstance(template, dict):
        return {
            render_template(str(key), context): render_body_template(value, context)
            for key, value in template.items()
        }
    if isinstance(template, list):
        return [render_body_template(value, context) for value in template]
    if not isinstance(template, str):
        return template

    match = _FULL_PLACEHOLDER.fullmatch(template)
    if match:
        # Same lookup as text rendering (including the `initial_context.`
        # alias and fallbacks), so only the output type differs.
        value = _resolve_template_value(
            match.group(1).strip(),
            match.group(2).strip() if match.group(2) else None,
            match.group(3).strip() if match.group(3) else None,
            context,
            None,
        )
        if value is not None and not isinstance(value, str):
            return value
    return render_template(template, context)


def render_url_template(
    url: str,
    context: Dict[str, Any],
    *,
    allow_missing_in_query: bool = False,
    host_context: Optional[Dict[str, Any]] = None,
) -> str:
    """Render URL placeholders with shared template semantics and URL safety.

    Values are resolved by the same logic used by :func:`render_template`, then
    percent-encoded before substitution. Template variables may be used in the
    path and query. In hosted mode the hostname may use only
    ``{{initial_context.<key>}}``, rendered from ``host_context``.
    OSS renders the whole URL from ``context``.

    With ``allow_missing_in_query`` a variable without a value in the query
    string or fragment renders as an empty string instead of raising. The
    scheme, host and path still require every value, so a missing id can never
    turn ``/accounts/{{id}}`` into a request to ``/accounts/``.
    """

    configured = parse_destination(url, Destination.HTTP_TEMPLATE) if hosted() else None
    templated_host = configured is not None and has_templated_host(url)
    if templated_host and host_context is None:
        raise ValueError("Hostname variables are not available for this URL.")

    if url.count("{{") != url.count("}}"):
        if url.count("{{") > url.count("}}"):
            raise ValueError("Malformed URL template: unmatched '{{' found.")
        raise ValueError("Malformed URL template: unmatched '}}' found.")

    if "{{{{" in url:
        raise ValueError("Malformed URL template: nested '{{' found.")

    if not url or "{{" not in url:
        return url

    def _format_url_value(
        variable_path: str,
        value: Any,
        filter_name: Optional[str],
    ) -> str:
        if value in (None, "") and lenient:
            return ""
        if value is None:
            raise ValueError(f"URL template variable '{variable_path}' has no value.")
        if value == "" and filter_name is None:
            raise ValueError(
                f"URL template variable '{variable_path}' resolved to an empty string."
            )
        if isinstance(value, list):
            raise ValueError("Arrays cannot be rendered directly into a URL.")
        if isinstance(value, dict):
            raise ValueError("Objects cannot be rendered directly into a URL.")

        rendered_value = str(value).lower() if isinstance(value, bool) else str(value)
        return quote(rendered_value, safe="")

    # Both parts share the timezone a {{current_time_<TZ>}} anywhere in the
    # URL sets, as they would in a single render pass.
    url_tz = _extract_timezone_from_template(url)

    def _render(part: str) -> str:
        return _render_string(
            part,
            context,
            value_formatter=_format_url_value,
            replace_escaped_newlines=False,
            default_tz=url_tz,
        )

    # The query (or fragment) starts at the first literal "?" or "#".
    # Placeholder text such as a fallback may contain either, so mask
    # placeholders before searching.
    masked = re.sub(TEMPLATE_VAR_PATTERN, lambda m: "_" * len(m.group(0)), url)
    split_at = min(
        (i for i in (masked.find("?"), masked.find("#")) if i != -1),
        default=len(url),
    )
    lenient = False
    if templated_host:
        # Render the host from host_context only.
        scheme, _, rest = url.partition("://")
        authority = template_authority(url)
        host = _render_string(
            authority,
            {"initial_context": host_context},
            value_formatter=_format_url_value,
            replace_escaped_newlines=False,
            default_tz=url_tz,
        )
        rendered_url = f"{scheme}://{host}" + _render(
            url[len(scheme) + 3 + len(authority) : split_at]
        )
    else:
        rendered_url = _render(url[:split_at])
    lenient = allow_missing_in_query
    rendered_url += _render(url[split_at:])

    if "{{" in rendered_url or "}}" in rendered_url:
        raise ValueError("Malformed URL template: invalid placeholder syntax.")

    if configured is not None:
        rendered = parse_destination(rendered_url, Destination.HTTP)
        if templated_host:
            # Host may change; scheme and port may not.
            same_origin = (configured.scheme, configured.port) == (
                rendered.scheme,
                rendered.port,
            ) and is_plain_rendered_host(rendered)
        else:
            same_origin = (configured.scheme, configured.netloc) == (
                rendered.scheme,
                rendered.netloc,
            )
        if not same_origin:
            raise ValueError("URL placeholders cannot change the configured origin.")

    original_parsed = urlparse(url)
    rendered_parsed = urlparse(rendered_url)
    if original_parsed.scheme != rendered_parsed.scheme:
        raise ValueError(
            "URL placeholders cannot alter the scheme of the configured endpoint."
        )

    try:
        rendered_hostname = rendered_parsed.hostname
    except ValueError as exc:
        raise ValueError("URL template rendered an invalid hostname.") from exc

    if rendered_parsed.scheme not in {"http", "https"} or not rendered_hostname:
        raise ValueError("URL template must render to a valid HTTP or HTTPS URL.")

    return rendered_url
