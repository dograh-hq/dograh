"""Only new, explicitly enrolled voice runs participate in recovery."""

import sqlalchemy as sa
from alembic import op

revision = "7e1dc99f8b32"
down_revision = "4f127b8c3a9d"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "workflow_runs",
        sa.Column("voice_recovery_at", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    with op.get_context().autocommit_block():
        op.drop_index(
            "idx_voice_recovery",
            table_name="workflow_runs",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.create_index(
            "idx_voice_recovery",
            "workflow_runs",
            ["voice_recovery_at", "id"],
            postgresql_where=sa.text(
                "is_completed IS FALSE AND voice_recovery_at IS NOT NULL"
            ),
            postgresql_concurrently=True,
        )


def downgrade():
    with op.get_context().autocommit_block():
        op.drop_index(
            "idx_voice_recovery",
            table_name="workflow_runs",
            postgresql_concurrently=True,
            if_exists=True,
        )
    op.drop_column("workflow_runs", "voice_recovery_at")
