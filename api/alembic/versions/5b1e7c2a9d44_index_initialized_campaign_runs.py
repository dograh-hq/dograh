"""Index campaign runs that have not started, for the stale-call scan.

Revision ID: 5b1e7c2a9d44
Revises: 5d2f8b1c7e43
"""

import sqlalchemy as sa
from alembic import op

revision = "5b1e7c2a9d44"
down_revision = "5d2f8b1c7e43"
branch_labels = None
depends_on = None


def upgrade():
    with op.get_context().autocommit_block():
        # An interrupted concurrent build can leave an invalid index behind.
        # Rebuild on retry rather than treating its existence as success.
        op.drop_index(
            "idx_workflow_runs_campaign_initialized",
            table_name="workflow_runs",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.create_index(
            "idx_workflow_runs_campaign_initialized",
            "workflow_runs",
            ["id"],
            postgresql_where=sa.text(
                "campaign_id IS NOT NULL AND state = 'initialized'"
            ),
            postgresql_concurrently=True,
        )


def downgrade():
    with op.get_context().autocommit_block():
        op.drop_index(
            "idx_workflow_runs_campaign_initialized",
            table_name="workflow_runs",
            postgresql_concurrently=True,
            if_exists=True,
        )
