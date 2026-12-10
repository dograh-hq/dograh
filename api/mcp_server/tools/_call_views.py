"""Shared projections for the call tools.

`list_calls`, `get_call_stats` and `get_call` all describe the same run rows to
a model, so the rules that keep that description safe live here once:

- a failure is reported as one redacted line, never as raw exception text;
- phone numbers are masked wherever they turn up, including inside free text;
- no single string is allowed to dominate a tool result.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

from api.db.workflow_run_client import FAILED_CALL_STATUSES
from api.enums import CallType
from api.errors.failure import redact_failure_message

MAX_STRING_LENGTH = 2000
MAX_ERROR_LENGTH = 300
MASK_CHARACTER = "•"

# E.164 calling codes are prefix-free: one digit for the NANP and Russia /
# Kazakhstan, two digits for the codes below, three digits for everything else.
_ONE_DIGIT_CALLING_CODES = frozenset({"1", "7"})
_TWO_DIGIT_CALLING_CODES = frozenset(
    "20 27 30 31 32 33 34 36 39 40 41 43 44 45 46 47 48 49 51 52 53 54 55 56 57 58 "
    "60 61 62 63 64 65 66 81 82 84 86 90 91 92 93 94 95 98".split()
)

# One scan decides what is a phone number and what only looks like one. The
# `keep` alternatives come first so an identifier or a timestamp is consumed
# whole and never reaches the phone alternatives.
_PHONE_SCAN_RE = re.compile(
    r"(?P<keep>"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?"
    r")"
    r"|(?<![\w.+])(?P<phone>"
    r"\+\d(?:[\s().-]{0,2}\d){6,14}"  # +CC and 7-15 digits, any grouping
    r"|\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}"  # 415-555-2671, (415) 555 2671
    r"|\d(?:[\s-]?\d){9,14}"  # 10-15 digits, optionally grouped
    r")(?!\w|\.\d)"
)
# A whole value that is nothing but a number: 7+ digits with optional grouping.
_PHONE_VALUE_RE = re.compile(r"\+?[\d\s().-]{7,24}")
# Keys whose value is a phone number even when it is too short or too oddly
# written for the free-text scan to be sure of.
_PHONE_KEY_RE = re.compile(
    r"phone|mobile|msisdn|whatsapp"
    r"|(?:^|_)(?:caller|callee|called|from|to|ani|dnis|cell|tel|callback"
    r"|destination|dialed|transfer|forward)(?:_?(?:number|num|no))?$"
    r"|(?:^|_)caller_?id$",
    re.IGNORECASE,
)

REDACTED = "[redacted]"
_SECRET_NAMES = (
    r"api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|private[_-]?key|password|passwd|secret|authorization"
)
# Keys whose value is a credential whatever it looks like. `token` only counts
# as the last word, so `max_tokens` and `dograh_token_usage` are left alone.
_SECRET_KEY_RE = re.compile(
    rf"{_SECRET_NAMES}|(?:^|[_-])token$|(?:^|[_-])credentials?$|signature",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(r"(?i)(\b(?:https?|wss?)://)([^/@\s]+)@")
# Query parameters that carry a credential, including the presigned-URL ones.
_URL_SECRET_RE = re.compile(
    rf"(?i)([?&](?:{_SECRET_NAMES}|token|signature|sig|key|x-amz-[a-z-]+)=)"
    r"([^&#\s\"']+)"
)
# "Bearer <token>" with a token-length value, so "the basic plan" survives.
_AUTH_SCHEME_RE = re.compile(r"(?i)(\b(?:basic|bearer)\s+)[A-Za-z0-9._~+/=-]{16,}")
# `name: value` and `name=value` inside text, as in a tool result stored as a
# string. The names are the ones `_SECRET_KEY_RE` redacts as dictionary keys,
# so `{'token': '...'}` is covered whether it arrives as a dict or as its repr.
# A quoted value is taken whole, spaces included.
_SECRET_TEXT_NAMES = (
    rf"(?:{_SECRET_NAMES}"
    r"|(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_-])*(?:token|credentials?)"
    r"|[A-Za-z0-9_-]*signature)"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    rf"(?i)([\"']?{_SECRET_TEXT_NAMES}[\"']?\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;\"'}]+)"
)


def require_organization(user: Any) -> int:
    """The caller's organization id, or a 403 when no organization is selected.

    Run lookups fall back to an unscoped query when the organization id is
    falsy, so a tool must never pass one through without checking it.
    """
    organization_id = getattr(user, "selected_organization_id", None)
    if not organization_id:
        raise HTTPException(
            status_code=403,
            detail="No organization is selected for this API key or session",
        )
    return organization_id


def parse_since(since: str | None) -> datetime | None:
    """Parse the `since` argument: an ISO date or datetime, UTC when naive."""
    if since is None or not str(since).strip():
        return None
    try:
        parsed = datetime.fromisoformat(str(since).strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=(
                f"since must be an ISO date or datetime such as 2026-01-31 or "
                f"2026-01-31T09:00:00Z; got {since!r}"
            ),
        ) from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_call_type(call_type: str | None) -> str | None:
    if call_type is None or not str(call_type).strip():
        return None
    allowed = [member.value for member in CallType]
    value = str(call_type).strip().lower()
    if value not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"call_type must be one of {allowed}; got {call_type!r}",
        )
    return value


# ---------------------------------------------------------------------------
# Phone masking
# ---------------------------------------------------------------------------


def _calling_code_length(digits: str) -> int:
    if digits[:1] in _ONE_DIGIT_CALLING_CODES:
        return 1
    if digits[:2] in _TWO_DIGIT_CALLING_CODES:
        return 2
    return 3


def mask_phone_number(value: str) -> str:
    """Keep the country code and the last two digits: ``+91••••••••21``.

    A number written without a leading ``+`` carries no reliable country code,
    so only its last two digits survive.
    """
    digits = re.sub(r"\D", "", value)
    if len(digits) < 4:
        return value
    if value.lstrip().startswith("+"):
        code = digits[: _calling_code_length(digits)]
        rest = digits[len(code) :]
        return f"+{code}{MASK_CHARACTER * max(len(rest) - 2, 0)}{rest[-2:]}"
    return f"{MASK_CHARACTER * (len(digits) - 2)}{digits[-2:]}"


def mask_phone_numbers_in_text(text: str) -> str:
    """Mask every phone number inside free text, leaving ids and dates alone."""

    def replace(match: re.Match[str]) -> str:
        if match.group("keep") is not None:
            return match.group("keep")
        return mask_phone_number(match.group("phone"))

    return _PHONE_SCAN_RE.sub(replace, text)


def mask_phone_numbers(value: Any, *, key: str | None = None) -> Any:
    """Mask phone numbers anywhere in a JSON-like value.

    Strings are scanned as free text. A value stored under a key that names a
    phone number (``phone_number``, ``caller_number``, ``To``, ...) is masked
    even when it is short, written as a bare integer, or otherwise ambiguous.
    """
    if isinstance(value, dict):
        return {
            item_key: mask_phone_numbers(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [mask_phone_numbers(item, key=key) for item in value]
    phone_key = bool(key and _PHONE_KEY_RE.search(key))
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and phone_key and len(str(abs(value))) >= 7:
        return mask_phone_number(str(value))
    if isinstance(value, str):
        if phone_key and _PHONE_VALUE_RE.fullmatch(value.strip()):
            if len(re.sub(r"\D", "", value)) >= 7:
                return mask_phone_number(value.strip())
        return mask_phone_numbers_in_text(value)
    return value


# ---------------------------------------------------------------------------
# Redaction and size limits
# ---------------------------------------------------------------------------


def cap_string(text: str, limit: int = MAX_STRING_LENGTH) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}… [truncated, {len(text) - limit} more characters]"


def redact_secrets_in_text(text: str) -> str:
    """Redact credentials embedded in a string that is otherwise ordinary text.

    Narrower than ``redact_failure_message``, which is tuned for exception text
    and would also rewrite everyday phrases ("the basic plan") in a transcript.
    """
    text = _URL_USERINFO_RE.sub(r"\1[redacted]@", text)
    text = _URL_SECRET_RE.sub(r"\1[redacted]", text)
    text = _AUTH_SCHEME_RE.sub(r"\1[redacted]", text)
    return _SECRET_ASSIGNMENT_RE.sub(r"\1[redacted]", text)


def scrub(value: Any, *, mask_phones: bool = True) -> Any:
    """Make a JSON-like value safe to hand to a model.

    Values stored under a secret-looking key and credentials embedded in text
    are redacted, phone numbers are masked (unless the caller opted out), and
    long strings are cut with a note saying how much was dropped.
    """
    if mask_phones:
        value = mask_phone_numbers(value)
    return _redact_and_cap(value)


def _redact_and_cap(value: Any, *, key: str | None = None) -> Any:
    if key and _SECRET_KEY_RE.search(key) and value not in (None, "", [], {}):
        return REDACTED
    if isinstance(value, dict):
        return {
            item_key: _redact_and_cap(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_and_cap(item) for item in value]
    if isinstance(value, str):
        return cap_string(redact_secrets_in_text(value))
    return value


def one_line(text: object, limit: int = MAX_ERROR_LENGTH) -> str:
    """Collapse whitespace, redact credentials and bound the length."""
    collapsed = " ".join(redact_failure_message(text).split())
    if len(collapsed) <= limit:
        return collapsed
    return f"{collapsed[:limit]}… [truncated]"


# ---------------------------------------------------------------------------
# Failure facts
# ---------------------------------------------------------------------------


def is_failed_call(facts: dict) -> bool:
    """Whether a run was rejected before starting or ended on an error.

    ``facts`` carries the recorded values the DB client reads for a run:
    ``recorded_error``, ``call_status``, ``call_disposition`` and
    ``pipeline_errors``.
    """
    return bool(
        facts.get("recorded_error")
        or facts.get("call_status") in FAILED_CALL_STATUSES
        or facts.get("call_disposition") in FAILED_CALL_STATUSES
        or any(error.get("fatal") for error in facts.get("pipeline_errors") or [])
    )


def call_error(facts: dict) -> str | None:
    """One line saying why a call failed or was rejected, else None.

    Dograh does not store a classified, customer-facing message on the run (the
    classifier in ``api.errors.failure`` only logs one), so this is the error
    text the run itself recorded, with credentials redacted and phone numbers
    masked. Preference order: the rejection written before the pipeline
    started, the pipeline error that ended the call, then the bare status with
    any carrier codes.
    """
    if not is_failed_call(facts):
        return None

    recorded = facts.get("recorded_error")
    pipeline_errors = [
        error for error in facts.get("pipeline_errors") or [] if error.get("error")
    ]
    fatal_errors = [error for error in pipeline_errors if error.get("fatal")]
    if recorded:
        message = str(recorded)
    elif fatal_errors or pipeline_errors:
        message = str((fatal_errors or pipeline_errors)[-1]["error"])
    else:
        status = facts.get("call_status") or facts.get("call_disposition")
        message = f"Call ended with status '{status}'"

    codes = []
    if facts.get("telephony_error_code"):
        codes.append(f"carrier error code {facts['telephony_error_code']}")
    if facts.get("telephony_sip_code"):
        codes.append(f"SIP {facts['telephony_sip_code']}")
    if codes:
        message = f"{message} ({', '.join(codes)})"
    return mask_phone_numbers_in_text(one_line(message))


def run_failure_facts(run: Any) -> dict:
    """The same failure facts the list query returns, read off a loaded run."""
    gathered_context = run.gathered_context or {}
    events = (run.logs or {}).get("realtime_feedback_events") or []
    return {
        "recorded_error": gathered_context.get("error"),
        "call_status": gathered_context.get("call_status"),
        "call_disposition": gathered_context.get("call_disposition"),
        "telephony_error_code": gathered_context.get("telephony_error_code"),
        "telephony_sip_code": gathered_context.get("telephony_sip_code"),
        "pipeline_errors": [
            event.get("payload") or {}
            for event in events
            if isinstance(event, dict) and event.get("type") == "rtf-pipeline-error"
        ],
    }
