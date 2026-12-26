"""Invalidate previous local sessions on password change."""

import sqlalchemy as sa
from alembic import op

revision = "7382d3120bcd"
down_revision = "ce9841b307ad"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("password_version", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("users", "password_version")
