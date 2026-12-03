"""Index workflow_runs.queued_run_id for campaign claim handling.

Returning unprocessed campaign claims runs an UPDATE on queued_runs with a
NOT EXISTS lookup on workflow_runs.queued_run_id. Without an index each lookup
scans workflow_runs; on large tables that took over a minute, past the batch
job's timeout, so claims stayed in "processing" and campaigns stalled.

The index is built CONCURRENTLY so live calls keep writing workflow_runs
while it builds. An existing valid index with this name (for example one an
operator created by hand ahead of this migration) is kept as is; an invalid
one, left by an interrupted concurrent build, is dropped and rebuilt. Only an
index on the workflow_runs table the migration resolves counts; a same-named
index in another schema does not.

Downgrade drops the index even when upgrade adopted a hand-made one, so the
schema matches the previous revision. Rolling back brings back the slow
claim-return lookup; recreate the index by hand if you need to stay on the
older revision.

Revision ID: eac3f1de7658
Revises: f3a9c21b7e40
"""

import sqlalchemy as sa
from alembic import op

revision = "eac3f1de7658"
down_revision = "f3a9c21b7e40"
branch_labels = None
depends_on = None

INDEX_NAME = "idx_workflow_runs_queued_run_id"


def _index_is_valid(bind) -> bool | None:
    """True if the index exists and is valid, False if invalid, None if absent.

    Looks only at indexes on the workflow_runs table this connection resolves
    (through its search_path), the one create_index below would build on.
    """
    return bind.execute(
        sa.text(
            "SELECT i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indrelid = to_regclass('workflow_runs') "
            "AND c.relname = :name"
        ),
        {"name": INDEX_NAME},
    ).scalar()


def upgrade():
    with op.get_context().autocommit_block():
        valid = _index_is_valid(op.get_bind())
        if valid:
            return
        if valid is False:
            op.drop_index(
                INDEX_NAME,
                table_name="workflow_runs",
                postgresql_concurrently=True,
                if_exists=True,
            )
        op.create_index(
            INDEX_NAME,
            "workflow_runs",
            ["queued_run_id"],
            postgresql_where=sa.text("queued_run_id IS NOT NULL"),
            postgresql_concurrently=True,
        )


def downgrade():
    with op.get_context().autocommit_block():
        op.drop_index(
            INDEX_NAME,
            table_name="workflow_runs",
            postgresql_concurrently=True,
            if_exists=True,
        )
