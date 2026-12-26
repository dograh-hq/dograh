"""Validate active node destinations across all workflow authoring surfaces."""

import asyncio
from typing import Any

from api.services.workflow.errors import ItemKind, WorkflowError
from api.utils.url_security import (
    Destination,
    hosted,
    resolve_destination,
    validate_outbound_headers,
)


class WorkflowDestinationError(ValueError):
    def __init__(self, errors: list[WorkflowError]):
        self.errors = errors
        super().__init__(errors[0]["message"])


def _active_fields(data):
    mode = data.get("pre_call_fetch_mode")
    if mode in ("always", "inbound", "outbound") or (
        mode is None and data.get("pre_call_fetch_enabled")
    ):
        yield "pre_call_fetch_url", Destination.HTTP_TEMPLATE, "pre_call_fetch_headers"
    if data.get("enabled", True):
        yield "endpoint_url", Destination.HTTP, "custom_headers"
    if (
        data.get("qa_enabled", True)
        and not data.get("qa_use_workflow_llm", True)
        and data.get("qa_provider") == "azure"
    ):
        yield "qa_endpoint", Destination.MODEL, None


async def validate_workflow_destinations(
    definition: dict[str, Any] | None,
) -> list[WorkflowError]:
    if not hosted() or not definition:
        return []

    slots = asyncio.Semaphore(4)

    async def allowed(url, purpose):
        async with slots:
            try:
                await resolve_destination(url, purpose)
            except ValueError:
                return False
        return True

    fields = []
    errors = []
    for node in definition.get("nodes") or []:
        if not isinstance(node, dict) or not isinstance(node.get("data"), dict):
            continue
        data = node["data"]
        for field, purpose, header_field in _active_fields(data):
            value = data.get(field)
            if value is None or value == "":
                continue
            if header_field:
                headers = data.get(header_field)
                if not isinstance(headers, list):
                    headers = []
                try:
                    validate_outbound_headers(
                        h["key"]
                        for h in headers
                        if isinstance(h, dict) and isinstance(h.get("key"), str)
                    )
                except ValueError as exc:
                    errors.append(
                        WorkflowError(
                            kind=ItemKind.node,
                            id=node.get("id"),
                            field=f"data.{header_field}",
                            message=str(exc),
                        )
                    )
            fields.append(
                (
                    node.get("id"),
                    field,
                    (value if isinstance(value, str) else "", purpose),
                )
            )

    # Share repeated endpoints. Each free slot can start the next lookup immediately.
    keys = list(dict.fromkeys(key for _, _, key in fields))
    results = await asyncio.gather(*(allowed(*key) for key in keys))
    targets = dict(zip(keys, results, strict=True))
    errors.extend(
        WorkflowError(
            kind=ItemKind.node,
            id=node_id,
            field=f"data.{field}",
            message=f"{field} must use a valid public destination.",
        )
        for node_id, field, key in fields
        if not targets[key]
    )
    return errors
