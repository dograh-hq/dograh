"""Format workflow run usage for public API responses."""

from decimal import ROUND_HALF_UP, Decimal


def format_public_usage_info(usage_info: dict | None) -> dict | None:
    if not usage_info:
        return None

    return {
        "llm": usage_info.get("llm") or {},
        "tts": usage_info.get("tts") or {},
        "stt": usage_info.get("stt") or {},
        "call_duration_seconds": usage_info.get("call_duration_seconds"),
    }


def format_public_cost_info(
    cost_info: dict | None, usage_info: dict | None
) -> dict | None:
    """Return the legacy response shape without doing local cost accounting."""
    duration = None
    if usage_info and usage_info.get("call_duration_seconds") is not None:
        duration = int(round(usage_info.get("call_duration_seconds") or 0))
    elif cost_info and cost_info.get("call_duration_seconds") is not None:
        duration = int(round(cost_info.get("call_duration_seconds") or 0))

    dograh_token_usage = 0
    if cost_info:
        if "dograh_token_usage" in cost_info:
            dograh_token_usage = cost_info.get("dograh_token_usage") or 0
        elif "total_cost_usd" in cost_info:
            # PostgreSQL's numeric round also rounds ties away from zero.
            legacy_tokens = Decimal(str(cost_info["total_cost_usd"])) * 100
            dograh_token_usage = float(
                legacy_tokens.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            )

    if duration is None and dograh_token_usage == 0:
        return None

    return {
        "dograh_token_usage": dograh_token_usage,
        "call_duration_seconds": duration,
    }
