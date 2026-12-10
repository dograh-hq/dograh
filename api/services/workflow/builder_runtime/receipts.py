"""What actually ran in a turn, stated by the harness and not by the model."""

from collections import Counter


def receipt(kind: str, **fields) -> dict:
    return {"kind": kind, **fields}


def add_receipt(state: dict, kind: str, **fields) -> list[dict]:
    return [*state.get("receipts", []), receipt(kind, **fields)]


def bump(state: dict, **counts: int) -> dict:
    """Conversation-level totals shown in the history list."""
    changes = dict(state.get("changes") or {})
    for key, amount in counts.items():
        changes[key] = changes.get(key, 0) + amount
    return changes


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def status_line(receipts: list[dict], *, changed: bool, saved_agent: bool) -> str:
    """One line under a reply: what was changed and what was checked."""
    kinds = Counter(item["kind"] for item in receipts)
    parts = []
    edits = sum(item.get("edits", 0) for item in receipts if item["kind"] == "edit")
    if kinds["write"]:
        parts.append("Wrote the agent" if not saved_agent else "Rewrote the agent")
    if edits:
        parts.append(f"Applied {_plural(edits, 'edit')}")
    if kinds["tool_created"]:
        parts.append(f"Created {_plural(kinds['tool_created'], 'tool')}")
    if kinds["tool_updated"]:
        parts.append(f"Updated {_plural(kinds['tool_updated'], 'tool')}")
    if kinds["settings_changed"]:
        parts.append("Changed voice and model settings")
    if kinds["rejected"]:
        parts.append(f"{_plural(kinds['rejected'], 'change')} not approved")
    if changed:
        parts.append("Validated" if kinds["validated"] else "Not validated")
        parts.append("Not tested on a call")
    elif not parts:
        parts.append("No changes made")
    setup = next(
        (item for item in reversed(receipts) if item["kind"] == "checklist"), None
    )
    if setup and (setup.get("added") or setup.get("resolved")):
        bits = []
        if setup.get("added"):
            bits.append(f"{setup['added']} new")
        if setup.get("resolved"):
            bits.append(f"{setup['resolved']} resolved")
        bits.append(f"{setup.get('open', 0)} open")
        parts.append("Setup checklist: " + ", ".join(bits))
    return ". ".join(parts) + "."


def changes_summary(changes: dict | None) -> str:
    """ "3 edits, 1 tool created" for a conversation, or "No changes"."""
    changes = changes or {}
    parts = []
    if changes.get("drafts"):
        parts.append(_plural(changes["drafts"], "draft"))
    if changes.get("edits"):
        parts.append(_plural(changes["edits"], "edit"))
    if changes.get("tools_created"):
        parts.append(f"{_plural(changes['tools_created'], 'tool')} created")
    if changes.get("tools_updated"):
        parts.append(f"{_plural(changes['tools_updated'], 'tool')} updated")
    if changes.get("settings_changed"):
        parts.append(_plural(changes["settings_changed"], "settings change"))
    return ", ".join(parts) or "No changes"
