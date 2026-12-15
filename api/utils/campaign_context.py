"""Case-insensitive template lookup for campaign input columns only."""

from collections.abc import Iterable
from functools import cached_property


class CampaignColumns:
    """A call-local index of original column names. Never store customer values."""

    def __init__(self, keys: Iterable[str]):
        self._keys = tuple(keys)

    @cached_property
    def index(self) -> dict[str, str | None]:
        result: dict[str, str | None] = {}
        for key in self._keys:
            if isinstance(key, str):
                folded = key.casefold()
                # Old rows may contain ambiguous keys. Only exact matches are safe.
                result[folded] = None if folded in result else key
        return result


class CampaignContext(dict):
    """Keep column lookup metadata out of serialized context and ordinary dict access."""

    def __init__(self, initial, columns: CampaignColumns):
        super().__init__(initial)
        self.columns = columns

    def copy(self):
        return CampaignContext(self, self.columns)


def template_value(context: dict, key: str):
    """Resolve only campaign columns on a miss, never aliases for gathered values."""
    if key in context:
        return context[key]
    initial = (
        context if type(context) is CampaignContext else context.get("initial_context")
    )
    if type(initial) is CampaignContext:
        original = initial.columns.index.get(key.casefold())
        # Only alias a column already visible at this level. Webhook and tool
        # payloads keep initial values behind the initial_context namespace.
        if original is not None and original in context:
            return initial.get(original)
    return None
