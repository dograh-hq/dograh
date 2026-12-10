"""Workspace names, member roles, invitations and instance settings.

Adds what workspaces and role-based access control need:

* ``organizations.name`` and ``organizations.default_member_role``
* ``organization_users.role`` and ``organization_users.created_at``
* ``organization_invitations``
* ``instance_settings`` (installation-wide key/value, e.g. the licence key)

Every membership that exists when this runs becomes ``owner``, which is what
members could already do before roles existed, so nobody loses access.
Memberships that existed before this migration get a null ``created_at``.

Revision ID: a7c4e9d2b1f0
Revises: eac3f1de7658
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a7c4e9d2b1f0"
down_revision = "eac3f1de7658"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("organizations", sa.Column("name", sa.String(), nullable=True))
    op.add_column(
        "organizations",
        sa.Column(
            "default_member_role",
            sa.String(),
            nullable=False,
            server_default=sa.text("'admin'"),
        ),
    )

    # A constant server default is a metadata-only change in PostgreSQL 11+,
    # so this does not rewrite organization_users.
    op.add_column(
        "organization_users",
        sa.Column(
            "role", sa.String(), nullable=False, server_default=sa.text("'owner'")
        ),
    )
    # Added without a default first so existing rows stay null ("joined before
    # we tracked it"), then given a default for new rows.
    op.add_column(
        "organization_users",
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.alter_column("organization_users", "created_at", server_default=sa.text("now()"))

    op.create_table(
        "organization_invitations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column(
            "invited_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "accepted_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_organization_invitations_id", "organization_invitations", ["id"]
    )
    op.create_index(
        "ix_organization_invitations_token_hash",
        "organization_invitations",
        ["token_hash"],
        unique=True,
    )
    op.create_index(
        "ix_organization_invitations_organization_id",
        "organization_invitations",
        ["organization_id"],
    )
    op.create_index(
        "uq_organization_invitations_pending",
        "organization_invitations",
        ["organization_id", sa.text("lower(email)")],
        unique=True,
        postgresql_where=sa.text("accepted_at IS NULL AND revoked_at IS NULL"),
    )

    op.create_table(
        "instance_settings",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("value", postgresql.JSONB(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("instance_settings")
    op.drop_index(
        "uq_organization_invitations_pending", table_name="organization_invitations"
    )
    op.drop_index(
        "ix_organization_invitations_organization_id",
        table_name="organization_invitations",
    )
    op.drop_index(
        "ix_organization_invitations_token_hash",
        table_name="organization_invitations",
    )
    op.drop_index(
        "ix_organization_invitations_id", table_name="organization_invitations"
    )
    op.drop_table("organization_invitations")
    op.drop_column("organization_users", "created_at")
    op.drop_column("organization_users", "role")
    op.drop_column("organizations", "default_member_role")
    op.drop_column("organizations", "name")
