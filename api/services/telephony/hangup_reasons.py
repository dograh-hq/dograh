"""Network-level reasons for calls that never connected.

``TelephonyCallStatus`` only says *that* a call failed (busy, no-answer,
failed, ...). Providers report *why* in their own vocabulary: Asterisk
sends a Q.850 hangup cause, Twilio a SIP response code. This module turns
those into one provider-agnostic ``telephony_reason`` so webhooks and
dashboards can tell an invalid number from a switched-off phone or a
congested network.
"""

from api.enums import TelephonyCallStatus

INVALID_NUMBER = "invalid_number"
NOT_REACHABLE = "not_reachable"
DECLINED = "declined"
BUSY = "busy"
NO_ANSWER = "no_answer"
CANCELED = "canceled"
NETWORK_CONGESTION = "network_congestion"
NETWORK_FAILURE = "network_failure"
FAILED = "failed"

# Q.850 cause codes (Asterisk ``ChannelDestroyed.cause``). Generic causes
# such as 31 (normal, unspecified) are deliberately absent so the call
# status is used instead.
_Q850_REASONS = {
    1: INVALID_NUMBER,  # Unallocated (unassigned) number
    2: NETWORK_FAILURE,  # No route to specified transit network
    3: NETWORK_FAILURE,  # No route to destination
    16: CANCELED,  # Normal clearing before answer
    17: BUSY,  # User busy
    18: NO_ANSWER,  # No user responding
    19: NO_ANSWER,  # No answer from user (user alerted)
    20: NOT_REACHABLE,  # Subscriber absent (switched off / out of coverage)
    21: DECLINED,  # Call rejected
    22: INVALID_NUMBER,  # Number changed
    27: NOT_REACHABLE,  # Destination out of order
    28: INVALID_NUMBER,  # Invalid number format
    34: NETWORK_CONGESTION,  # No circuit/channel available
    38: NETWORK_FAILURE,  # Network out of order
    41: NETWORK_FAILURE,  # Temporary failure
    42: NETWORK_CONGESTION,  # Switching equipment congestion
    44: NETWORK_CONGESTION,  # Requested circuit/channel not available
    47: NETWORK_CONGESTION,  # Resource unavailable, unspecified
}

# Final SIP response codes (e.g. Twilio ``SipResponseCode``).
_SIP_REASONS = {
    404: INVALID_NUMBER,
    410: INVALID_NUMBER,
    484: INVALID_NUMBER,
    485: INVALID_NUMBER,
    604: INVALID_NUMBER,
    480: NOT_REACHABLE,
    408: NO_ANSWER,
    486: BUSY,
    600: BUSY,
    603: DECLINED,
    487: CANCELED,
    502: NETWORK_FAILURE,
    503: NETWORK_CONGESTION,
    504: NETWORK_FAILURE,
}

_STATUS_REASONS = {
    TelephonyCallStatus.BUSY: BUSY,
    TelephonyCallStatus.NO_ANSWER: NO_ANSWER,
    TelephonyCallStatus.CANCELED: CANCELED,
    TelephonyCallStatus.FAILED: FAILED,
    TelephonyCallStatus.ERROR: FAILED,
}


def _as_int(value: object) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def q850_reason(cause: object) -> str | None:
    code = _as_int(cause)
    return _Q850_REASONS.get(code) if code is not None else None


def sip_reason(code: object) -> str | None:
    parsed = _as_int(code)
    return _SIP_REASONS.get(parsed) if parsed is not None else None


def hangup_cause(extra: dict) -> tuple[str | None, str | None]:
    """Q.850 hangup cause code and text from a provider status payload.

    Asterisk sends ``ari_cause``/``ari_cause_txt``. Pulse call logs carry
    ``hangupcausecode``/``hangupcause``, either flattened into the payload
    (call-log backfill) or nested under ``pulse_call_log`` (unanswered
    watchdog). Pulse's own ``disposition`` is coarser: a busy line comes
    back as "NO ANSWER" with cause 17 (USER_BUSY).
    """
    nested = extra.get("pulse_call_log")
    sources = [extra, nested if isinstance(nested, dict) else {}]
    for source in sources:
        for code_key, txt_key in (
            ("ari_cause", "ari_cause_txt"),
            ("hangupcausecode", "hangupcause"),
        ):
            code = source.get(code_key)
            if code not in (None, ""):
                txt = source.get(txt_key)
                return str(code), str(txt) if txt else None
    return None, None


def telephony_reason(status: TelephonyCallStatus, extra: dict) -> str:
    """Most specific reason available for a terminal not-connected call.

    Order: a reason the provider already normalized
    (``extra["telephony_reason"]``), then the Q.850 hangup cause (Asterisk,
    Pulse), then the SIP response code, then the call status itself.
    """
    explicit = extra.get("telephony_reason")
    if explicit:
        return str(explicit)

    return (
        q850_reason(hangup_cause(extra)[0])
        or sip_reason(extra.get("SipResponseCode"))
        or _STATUS_REASONS.get(status, FAILED)
    )
