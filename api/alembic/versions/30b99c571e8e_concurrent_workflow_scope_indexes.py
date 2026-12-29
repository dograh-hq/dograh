"""Build workspace and workflow keys without stopping writes.

The workflow/run key also supports per-workflow history ordered by run ID.
Keep the old workflow lookup available until its replacement is valid.
This revision contains only retryable concurrent DDL. The next revision
installs the referencing foreign keys in one transaction.

Revision ID: 30b99c571e8e
Revises: ba46645242b3
"""

import sqlalchemy as sa
from alembic import op

revision = "30b99c571e8e"
down_revision = "ba46645242b3"
branch_labels = None
depends_on = None

WORKSPACE_KEY = "uq_workflows_workspace_workflow"
WORKFLOW_KEY = "uq_workflow_runs_workflow_run"
OLD_LOOKUP = "idx_workflow_runs_workflow_id"


def _drop(table, name):
    op.drop_index(name, table_name=table, postgresql_concurrently=True, if_exists=True)


def _ensure(table, name, columns, *, unique):
    # A failed concurrent build can leave an invalid index. A retry can also
    # find a completed build if the process stopped before the version stamp.
    valid = op.get_bind().scalar(
        sa.text(
            "SELECT i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
        ),
        {"table": table, "name": name},
    )
    if valid:
        return
    if valid is False:
        _drop(table, name)
    op.create_index(name, table, columns, unique=unique, postgresql_concurrently=True)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _ensure("workflows", WORKSPACE_KEY, ["organization_id", "id"], unique=True)
        _ensure("workflow_runs", WORKFLOW_KEY, ["workflow_id", "id"], unique=True)
        _drop("workflow_runs", OLD_LOOKUP)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _ensure("workflow_runs", OLD_LOOKUP, ["workflow_id"], unique=False)
        _drop("workflow_runs", WORKFLOW_KEY)
        _drop("workflows", WORKSPACE_KEY)
