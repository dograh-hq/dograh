"""Automatic, restartable agent model conversion and local operator commands."""

import argparse
import asyncio
import json
import os
from collections import Counter

from loguru import logger

from api.db import db_client


async def migrate_inline_models(ctx):
    if os.environ.get("INLINE_MODEL_MIGRATION_PAUSED", "").lower() in {"1", "true"}:
        return
    after = 0
    totals = Counter()
    while organizations := await db_client.pending_inline_workspaces(after=after):
        for organization_id in organizations:
            try:
                totals.update(
                    await db_client.migrate_inline_models(
                        organization_id, action="apply"
                    )
                )
            except Exception as exc:
                # Another tick retries this workspace. SQL errors can contain
                # serialized settings, so emit the exception type alone.
                logger.warning(
                    "Agent model migration will retry workspace {} ({})",
                    organization_id,
                    type(exc).__name__,
                )
                totals["failed"] += 1
            after = organization_id
    if totals:
        logger.info("Agent model migration counts {}", dict(totals))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["dry-run", "status", "apply", "retry", "undo"]
    )
    parser.add_argument("organization_id", type=int)
    args = parser.parse_args()
    if args.action == "status":
        result = await db_client.inline_migration_status(args.organization_id)
    else:
        result = await db_client.migrate_inline_models(
            args.organization_id, action=args.action
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        # SQL exceptions can include the original settings as bind parameters.
        raise SystemExit(
            f"Agent model migration failed ({type(exc).__name__})."
        ) from None
