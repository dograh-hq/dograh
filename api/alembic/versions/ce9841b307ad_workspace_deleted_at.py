"""Retain a deleted workspace and its data while disabling access.

Revision ID: ce9841b307ad
Revises: 23d1c472b8ef
"""

import sqlalchemy as sa
from alembic import op

revision = "ce9841b307ad"
down_revision = "23d1c472b8ef"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "organizations",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("organizations", "deleted_at")
