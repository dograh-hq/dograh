"""Validate configured node destinations across all workflow authoring surfaces."""

import asyncio
from typing import Any

from api.services.workflow.errors import ItemKind, WorkflowError
from api.utils.url_security import Destination, hosted, resolve_destination

_NODE_DESTINATIONS = {
    "pre_call_fetch_url": Destination.HTTP_TEMPLATE,
    "endpoint_url": Destination.HTTP,
    "qa_endpoint": Destination.MODEL,
}


async def validate_workflow_destinations(
    definition: dict[str, Any] | None,
) -> list[WorkflowError]:
    if not hosted() or not definition:
        return []

    async def allowed(url: str, purpose: Destination) -> bool:
        try:
            await resolve_destination(url, purpose)
        except ValueError:
            return False
        return True

    # Avoid repeated lookups for a shared endpoint. Bound the number of DNS
    # jobs any single authoring request can submit to the shared executor.
    fields = []
    targets = {}
    for node in definition.get("nodes") or []:
        if not isinstance(node, dict) or not isinstance(node.get("data"), dict):
            continue
        for field, purpose in _NODE_DESTINATIONS.items():
            value = node["data"].get(field)
            if value is None or value == "":
                continue
            key = (value if isinstance(value, str) else "", purpose)
            fields.append((node.get("id"), field, key))
            targets[key] = False

    keys = list(targets)
    for start in range(0, len(keys), 4):
        batch = keys[start : start + 4]
        results = await asyncio.gather(*(allowed(*key) for key in batch))
        targets.update(zip(batch, results))

    return [
        WorkflowError(
            kind=ItemKind.node,
            id=node_id,
            field=f"data.{field}",
            message=f"{field} must use a valid public destination.",
        )
        for node_id, field, key in fields
        if not targets[key]
    ]
