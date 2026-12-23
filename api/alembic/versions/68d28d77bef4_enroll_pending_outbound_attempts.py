"""Enroll pre-deadline interactive placements that still await a callback."""

import sqlalchemy as sa
from alembic import op

revision = "68d28d77bef4"
down_revision = "7e1dc99f8b32"
branch_labels = None
depends_on = None


def _pending(row):
    context, logs = row.gathered_context, row.logs
    return (
        isinstance(context, dict)
        and context.get("call_initiation_uncertain") is True
        and context.get("call_recovery_token")
        and not context.get("call_id")
        and isinstance(logs, dict)
        and logs.get("outbound_uncertain_at")
    )


def upgrade():
    # PostgreSQL JSON extraction fails if any string in a document contains
    # an escaped NUL. Decode whole documents in bounded batches instead.
    conn = op.get_bind()
    runs = sa.table(
        "workflow_runs",
        sa.column("id", sa.Integer),
        sa.column("gathered_context", sa.JSON),
        sa.column("logs", sa.JSON),
        sa.column("voice_recovery_at", sa.DateTime(timezone=True)),
    )
    candidates = sa.select(runs.c.id, runs.c.gathered_context, runs.c.logs).where(
        sa.text(
            "is_completed IS FALSE AND campaign_id IS NULL AND voice_recovery_at IS NULL "
            "AND state = 'initialized' AND call_type = 'outbound'"
        )
    )
    last_id = 0
    while True:
        rows = conn.execute(
            candidates.where(runs.c.id > last_id).order_by(runs.c.id).limit(100)
        ).all()
        if not rows:
            return
        last_id = rows[-1].id
        ids = [r.id for r in rows if _pending(r)]
        if not ids:
            continue
        # Recheck only matches under lock. A callback may have just bound a call.
        locked = conn.execute(candidates.where(runs.c.id.in_(ids)).with_for_update())
        pending = [r.id for r in locked if _pending(r)]
        if pending:
            conn.execute(
                runs.update()
                .where(runs.c.id.in_(pending))
                .values(voice_recovery_at=sa.text("now() + interval '20 minutes'"))
            )


def downgrade():
    # Deadlines can have been renewed by live workers since the upgrade.
    pass
