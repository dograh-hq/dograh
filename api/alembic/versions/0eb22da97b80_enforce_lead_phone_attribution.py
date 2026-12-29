"""enforce lead phone attribution

Revision ID: 0eb22da97b80
Revises: ba46645242b3
Create Date: 2026-12-29 12:05:40.781565

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0eb22da97b80"
down_revision: str | None = "ba46645242b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SOURCE_TABLES = ("lead_records", "lead_submissions")


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_lead_link_phone", "lead_contact_phones", ["phone_id", "id"]
    )
    for table in ("lead_calls", *SOURCE_TABLES):
        op.create_foreign_key(
            f"fk_{table}_phone_link",
            table,
            "lead_contact_phones",
            ["phone_id", "link_id"],
            ["phone_id", "id"],
        )
        op.drop_constraint(f"{table}_link_id_fkey", table, type_="foreignkey")

    # Even when the number is shared (link_id is NULL), the phone must
    # belong to the workspace. A tombstone can clear both references.
    for table in SOURCE_TABLES:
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

    # Runs derive their workspace through workflows. Check it on the new
    # association table without adding columns or indexes to workflow_runs.
    op.execute("""
        CREATE FUNCTION check_lead_call_workspace() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM workflow_runs r
                JOIN workflows w ON w.id = r.workflow_id
                JOIN lead_phones p ON p.organization_id = w.organization_id
                WHERE r.id = NEW.workflow_run_id AND p.id = NEW.phone_id
            ) THEN
                RAISE foreign_key_violation USING MESSAGE =
                    'Lead call phone and workflow run must belong to the same workspace';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER lead_call_workspace
        BEFORE INSERT OR UPDATE OF workflow_run_id, phone_id ON lead_calls
        FOR EACH ROW EXECUTE FUNCTION check_lead_call_workspace()
    """)
    # Triggers only see future writes. Reject inconsistent existing calls
    # instead of silently reassigning their history to a different workspace.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM lead_calls c
                JOIN lead_phones p ON p.id = c.phone_id
                JOIN workflow_runs r ON r.id = c.workflow_run_id
                JOIN workflows w ON w.id = r.workflow_id
                WHERE p.organization_id IS DISTINCT FROM w.organization_id
            ) THEN
                RAISE foreign_key_violation USING MESSAGE =
                    'Existing lead call phone and workflow run belong to different workspaces';
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER lead_call_workspace ON lead_calls")
    op.execute("DROP FUNCTION check_lead_call_workspace()")
    op.drop_constraint("ck_lead_record_link_phone", "lead_records", type_="check")
    for table in SOURCE_TABLES:
        op.create_foreign_key(
            f"{table}_phone_id_fkey", table, "lead_phones", ["phone_id"], ["id"]
        )
        op.drop_constraint(f"fk_{table}_workspace_phone", table, type_="foreignkey")
    for table in ("lead_calls", *SOURCE_TABLES):
        op.create_foreign_key(
            f"{table}_link_id_fkey", table, "lead_contact_phones", ["link_id"], ["id"]
        )
        op.drop_constraint(f"fk_{table}_phone_link", table, type_="foreignkey")
    op.drop_constraint("uq_lead_link_phone", "lead_contact_phones", type_="unique")
