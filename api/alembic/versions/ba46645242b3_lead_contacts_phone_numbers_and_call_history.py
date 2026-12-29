"""lead contacts phone numbers and call history

Revision ID: ba46645242b3
Revises: d6eb2c17f890
Create Date: 2026-12-29 11:37:11.794612

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "ba46645242b3"
down_revision: str | None = "d6eb2c17f890"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lead_phones",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("phone", sa.Text(), nullable=False),
        sa.Column("first_source", sa.String(), nullable=False),
        sa.Column("last_call_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_lead_phone_workspace"),
        sa.UniqueConstraint("organization_id", "phone"),
    )
    op.create_table(
        "lead_contacts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("profile", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("merged_into_id", sa.Integer(), nullable=True),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("merged_into_id <> id", name="ck_lead_contact_merge"),
        sa.ForeignKeyConstraint(
            ["organization_id", "merged_into_id"],
            ["lead_contacts.organization_id", "lead_contacts.id"],
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_lead_contact_workspace"),
    )
    op.create_index(
        "ix_lead_contact_redirect",
        "lead_contacts",
        ["organization_id", "merged_into_id"],
        unique=False,
        postgresql_where=sa.text("merged_into_id IS NOT NULL"),
    )
    op.create_table(
        "lead_suppressions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("phone", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_by", sa.Integer(), nullable=True),
        sa.Column("release_reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.ForeignKeyConstraint(["released_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_lead_active_dnd",
        "lead_suppressions",
        ["organization_id", "phone"],
        unique=True,
        postgresql_where=sa.text("released_at IS NULL"),
    )
    op.create_table(
        "lead_contact_phones",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("contact_id", sa.Integer(), nullable=False),
        sa.Column("phone_id", sa.Integer(), nullable=False),
        sa.Column("is_primary", sa.Boolean(), nullable=False),
        sa.Column(
            "linked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("linked_by", sa.Integer(), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_by", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "ended_at >= linked_at", name="ck_lead_contact_phone_interval"
        ),
        sa.ForeignKeyConstraint(["ended_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["linked_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["organization_id", "contact_id"],
            ["lead_contacts.organization_id", "lead_contacts.id"],
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "phone_id"],
            ["lead_phones.organization_id", "lead_phones.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_lead_contacts_by_phone",
        "lead_contact_phones",
        ["organization_id", "phone_id", "ended_at"],
        unique=False,
    )
    op.create_index(
        "ix_lead_links_contact",
        "lead_contact_phones",
        ["organization_id", "contact_id"],
        unique=False,
    )
    op.create_index(
        "uq_lead_contact_phone",
        "lead_contact_phones",
        ["organization_id", "contact_id", "phone_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index(
        "uq_lead_contact_primary",
        "lead_contact_phones",
        ["organization_id", "contact_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL AND is_primary"),
    )
    op.create_table(
        "lead_syncs",
        sa.Column("integration_id", sa.Integer(), nullable=False),
        sa.Column("mapping", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("cursor", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "next_run_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("lease", sa.String(length=36), nullable=True),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("last_pulled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["integration_id"],
            ["integrations.id"],
        ),
        sa.PrimaryKeyConstraint("integration_id"),
    )
    op.create_index(
        op.f("ix_lead_syncs_next_run_at"), "lead_syncs", ["next_run_at"], unique=False
    )
    op.create_table(
        "lead_lists",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("match_field", sa.String(length=256), nullable=False),
        sa.Column("integration_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["integration_id"],
            ["lead_syncs.integration_id"],
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("integration_id"),
        sa.UniqueConstraint("organization_id", "name"),
    )
    op.create_table(
        "lead_imports",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("list_id", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("policy", sa.String(), nullable=False),
        sa.Column("counts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["list_id"],
            ["lead_lists.id"],
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "request_id"),
    )
    op.create_table(
        "lead_lookups",
        sa.Column("workflow_id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("list_id", sa.Integer(), nullable=True),
        sa.Column("fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("max_age_days", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["list_id"],
            ["lead_lists.id"],
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("workflow_id"),
    )
    op.create_table(
        "lead_records",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("list_id", sa.Integer(), nullable=False),
        sa.Column("link_id", sa.Integer(), nullable=True),
        sa.Column("phone_id", sa.Integer(), nullable=True),
        sa.Column("record_key", sa.Text(), nullable=False),
        sa.Column("fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "confirmed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["link_id"],
            ["lead_contact_phones.id"],
        ),
        sa.ForeignKeyConstraint(
            ["list_id"],
            ["lead_lists.id"],
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["phone_id"],
            ["lead_phones.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("list_id", "record_key"),
    )
    op.create_index(
        "ix_lead_records_directory",
        "lead_records",
        ["organization_id", "phone_id", "list_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_lead_records_link_id"), "lead_records", ["link_id"], unique=False
    )
    op.create_index(
        "ix_lead_records_lookup", "lead_records", ["list_id", "phone_id"], unique=False
    )
    op.create_table(
        "lead_calls",
        sa.Column("workflow_run_id", sa.Integer(), nullable=False),
        sa.Column("phone_id", sa.Integer(), nullable=False),
        sa.Column("link_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["link_id"],
            ["lead_contact_phones.id"],
        ),
        sa.ForeignKeyConstraint(
            ["phone_id"],
            ["lead_phones.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workflow_run_id"], ["workflow_runs.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("workflow_run_id"),
    )
    op.create_index(
        "ix_lead_calls_link", "lead_calls", ["link_id", "workflow_run_id"], unique=False
    )
    op.create_index(
        "ix_lead_calls_phone",
        "lead_calls",
        ["phone_id", "workflow_run_id"],
        unique=False,
    )
    op.create_table(
        "lead_pushes",
        sa.Column("integration_id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(length=256), nullable=True),
        sa.Column("expected_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("status", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["integration_id"],
            ["lead_syncs.integration_id"],
        ),
        sa.ForeignKeyConstraint(
            ["lead_id"],
            ["lead_records.id"],
        ),
        sa.PrimaryKeyConstraint("integration_id", "lead_id"),
    )
    op.create_index(
        "ix_lead_pending_push",
        "lead_pushes",
        ["integration_id", "lead_id"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_table(
        "lead_submissions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("record_id", sa.Integer(), nullable=False),
        sa.Column("link_id", sa.Integer(), nullable=True),
        sa.Column("phone_id", sa.Integer(), nullable=False),
        sa.Column("import_id", sa.Integer(), nullable=True),
        sa.Column("campaign_id", sa.Integer(), nullable=True),
        sa.Column("row_number", sa.Integer(), nullable=True),
        sa.Column("workflow_run_id", sa.Integer(), nullable=True),
        sa.Column("fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["lead_imports.id"],
        ),
        sa.ForeignKeyConstraint(
            ["link_id"],
            ["lead_contact_phones.id"],
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["phone_id"],
            ["lead_phones.id"],
        ),
        sa.ForeignKeyConstraint(
            ["record_id"],
            ["lead_records.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workflow_run_id"], ["workflow_runs.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("campaign_id", "row_number"),
        sa.UniqueConstraint("import_id", "row_number"),
        sa.UniqueConstraint("workflow_run_id"),
    )
    op.create_index(
        "ix_lead_history_phone",
        "lead_submissions",
        ["organization_id", "phone_id", "id"],
        unique=False,
    )
    op.create_index(
        "ix_lead_history_record", "lead_submissions", ["record_id", "id"], unique=False
    )
    op.create_index(
        op.f("ix_lead_submissions_link_id"),
        "lead_submissions",
        ["link_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_lead_submissions_link_id"), table_name="lead_submissions")
    op.drop_index("ix_lead_history_record", table_name="lead_submissions")
    op.drop_index("ix_lead_history_phone", table_name="lead_submissions")
    op.drop_table("lead_submissions")
    op.drop_index(
        "ix_lead_pending_push",
        table_name="lead_pushes",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_table("lead_pushes")
    op.drop_index("ix_lead_calls_phone", table_name="lead_calls")
    op.drop_index("ix_lead_calls_link", table_name="lead_calls")
    op.drop_table("lead_calls")
    op.drop_index("ix_lead_records_lookup", table_name="lead_records")
    op.drop_index(op.f("ix_lead_records_link_id"), table_name="lead_records")
    op.drop_index("ix_lead_records_directory", table_name="lead_records")
    op.drop_table("lead_records")
    op.drop_table("lead_lookups")
    op.drop_table("lead_imports")
    op.drop_table("lead_lists")
    op.drop_index(op.f("ix_lead_syncs_next_run_at"), table_name="lead_syncs")
    op.drop_table("lead_syncs")
    op.drop_index(
        "uq_lead_contact_primary",
        table_name="lead_contact_phones",
        postgresql_where=sa.text("ended_at IS NULL AND is_primary"),
    )
    op.drop_index(
        "uq_lead_contact_phone",
        table_name="lead_contact_phones",
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.drop_index("ix_lead_links_contact", table_name="lead_contact_phones")
    op.drop_index("ix_lead_contacts_by_phone", table_name="lead_contact_phones")
    op.drop_table("lead_contact_phones")
    op.drop_index(
        "uq_lead_active_dnd",
        table_name="lead_suppressions",
        postgresql_where=sa.text("released_at IS NULL"),
    )
    op.drop_table("lead_suppressions")
    op.drop_index(
        "ix_lead_contact_redirect",
        table_name="lead_contacts",
        postgresql_where=sa.text("merged_into_id IS NOT NULL"),
    )
    op.drop_table("lead_contacts")
    op.drop_table("lead_phones")
