"""OpenAI text model compatibility rules shared by the factory and model editor."""

import re
from urllib.parse import urlsplit

OPENAI_HOST = "api.openai.com"

# Keep the working Chat Completions paths stable, including dated snapshots.
# New model IDs default to Responses, regardless of their naming convention.
# Patterns are also sent to the editor and must work in JavaScript.
_SNAPSHOT = r"(?:-\d{4}-\d{2}-\d{2})?"
_LEGACY_CHAT = r"(?:ft:)?(?:gpt-3\.5-turbo|gpt-4(?:o|\.1|\.5)?|chatgpt-4o)(?:[-:]|$)"
_GPT5_CHAT = r"gpt-5(?:\.[1-6])?(?:-(?:mini|nano|chat-latest|luna|sol|terra))?"
LUNA_MODEL_PATTERN = rf"(^|/)gpt-6-luna{_SNAPSHOT}$"
OPENAI_CHAT_MODEL_PATTERN = (
    rf"(^|/)(?:{_LEGACY_CHAT}|{_GPT5_CHAT}{_SNAPSHOT}$)|{LUNA_MODEL_PATTERN}"
)
ASTRA_MODEL_PATTERN = rf"(^|/)gpt-6\.3-astra{_SNAPSHOT}$"


def openai_uses_responses(model: str, base_url: str | None) -> bool:
    """Use Responses by default only on OpenAI's own endpoint."""
    hostname = urlsplit(base_url).hostname if base_url else None
    if hostname and hostname != OPENAI_HOST:
        # A compatible gateway may only implement Chat Completions. Preserve
        # the existing Astra route for proxies that forward /responses.
        return bool(re.search(ASTRA_MODEL_PATTERN, model))
    return not re.search(OPENAI_CHAT_MODEL_PATTERN, model)
