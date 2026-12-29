"""Keep each lead call, workflow and phone in the same workspace.

Revision ID: b45177b965df
Revises: 30b99c571e8e
"""

import sqlalchemy as sa
from alembic import op

revision = "b45177b965df"
down_revision = "30b99c571e8e"
branch_labels = None
depends_on = None

PHONE_TABLES = ("lead_calls", "lead_records", "lead_submissions")


def upgrade() -> None:
    # Only the new association table needs a backfill. Derive the workspace
    # from the run, so a conflicting phone fails validation below.
    op.add_column("lead_calls", sa.Column("workflow_id", sa.Integer()))
    op.add_column("lead_calls", sa.Column("organization_id", sa.Integer()))
    op.execute("""
        UPDATE lead_calls AS c
        SET workflow_id = r.workflow_id, organization_id = w.organization_id
        FROM workflow_runs AS r
        JOIN workflows AS w ON w.id = r.workflow_id
        WHERE c.workflow_run_id = r.id
    """)
    op.alter_column("lead_calls", "workflow_id", nullable=False)
    op.alter_column("lead_calls", "organization_id", nullable=False)
    op.create_index(
        "ix_lead_calls_workspace_workflow",
        "lead_calls",
        ["organization_id", "workflow_id"],
    )
    # A move to another workflow can propagate only if it is still in the
    # same workspace. Neither parent can silently change the call's tenant.
    op.create_foreign_key(
        "fk_lead_calls_workflow_run",
        "lead_calls",
        "workflow_runs",
        ["workflow_id", "workflow_run_id"],
        ["workflow_id", "id"],
        ondelete="CASCADE",
        onupdate="CASCADE",
    )
    op.drop_constraint(
        "lead_calls_workflow_run_id_fkey", "lead_calls", type_="foreignkey"
    )
    op.create_foreign_key(
        "fk_lead_calls_workspace_workflow",
        "lead_calls",
        "workflows",
        ["organization_id", "workflow_id"],
        ["organization_id", "id"],
    )

    op.create_unique_constraint(
        "uq_lead_link_phone", "lead_contact_phones", ["phone_id", "id"]
    )
    for table in PHONE_TABLES:
        op.create_foreign_key(
            f"fk_{table}_phone_link",
            table,
            "lead_contact_phones",
            ["phone_id", "link_id"],
            ["phone_id", "id"],
        )
        op.drop_constraint(f"{table}_link_id_fkey", table, type_="foreignkey")
        # A shared number has no attributed link, but still has a workspace.
        op.create_foreign_key(
            f"fk_{table}_workspace_phone",
            table,
            "lead_phones",
            ["organization_id", "phone_id"],
            ["organization_id", "id"],
        )
        op.drop_constraint(f"{table}_phone_id_fkey", table, type_="foreignkey")
    op.create_check_constraint(
        "ck_lead_record_link_phone",
        "lead_records",
        "link_id IS NULL OR phone_id IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_constraint("ck_lead_record_link_phone", "lead_records", type_="check")
    for table in PHONE_TABLES:
        op.create_foreign_key(
            f"{table}_phone_id_fkey", table, "lead_phones", ["phone_id"], ["id"]
        )
        op.drop_constraint(f"fk_{table}_workspace_phone", table, type_="foreignkey")
        op.create_foreign_key(
            f"{table}_link_id_fkey", table, "lead_contact_phones", ["link_id"], ["id"]
        )
        op.drop_constraint(f"fk_{table}_phone_link", table, type_="foreignkey")
    op.drop_constraint("uq_lead_link_phone", "lead_contact_phones", type_="unique")
    op.create_foreign_key(
        "lead_calls_workflow_run_id_fkey",
        "lead_calls",
        "workflow_runs",
        ["workflow_run_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(
        "fk_lead_calls_workspace_workflow", "lead_calls", type_="foreignkey"
    )
    op.drop_constraint("fk_lead_calls_workflow_run", "lead_calls", type_="foreignkey")
    op.drop_index("ix_lead_calls_workspace_workflow", table_name="lead_calls")
    op.drop_column("lead_calls", "organization_id")
    op.drop_column("lead_calls", "workflow_id")
