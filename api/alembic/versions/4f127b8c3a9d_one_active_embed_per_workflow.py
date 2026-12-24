"""Restrict each workflow to one active embed secret."""

import sqlalchemy as sa
from alembic import op

revision = "4f127b8c3a9d"
down_revision = "5b1e7c2a9d44"
branch_labels = None
depends_on = None


def upgrade():
    # The UI managed the newest token only. Honor its deactivation even if
    # an earlier concurrent request left another token active.
    op.execute("""
        WITH ranked AS (
            SELECT id, row_number() OVER (
                PARTITION BY workflow_id ORDER BY created_at DESC NULLS LAST, id DESC
            ) AS position
            FROM embed_tokens
        )
        UPDATE embed_tokens SET is_active = false, updated_at = now()
        FROM ranked WHERE embed_tokens.id = ranked.id
          AND ranked.position > 1 AND embed_tokens.is_active
    """)
    op.create_index(
        "uq_embed_tokens_active_workflow",
        "embed_tokens",
        ["workflow_id"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )


def downgrade():
    # Previously disabled secrets must stay revoked.
    op.drop_index("uq_embed_tokens_active_workflow", table_name="embed_tokens")
