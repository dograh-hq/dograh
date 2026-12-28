"""Add public distribution controls and stable source IDs to product updates."""

import sqlalchemy as sa
from alembic import op

revision = "730021addaf1"
down_revision = "2caf41a8b905"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("product_updates", sa.Column("source_id", sa.Integer()))
    op.create_unique_constraint(
        "uq_product_updates_source_id", "product_updates", ["source_id"]
    )
    op.add_column(
        "product_updates",
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "product_updates",
        sa.Column("audience", sa.String(16), nullable=False, server_default="all"),
    )
    op.add_column("product_updates", sa.Column("min_version", sa.String(20)))
    op.add_column("product_updates", sa.Column("required_feature", sa.String(64)))
    op.add_column(
        "product_updates",
        sa.Column("notify", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade():
    op.drop_constraint(
        "uq_product_updates_source_id", "product_updates", type_="unique"
    )
    for column in (
        "source_id",
        "revision",
        "audience",
        "min_version",
        "required_feature",
        "notify",
    ):
        op.drop_column("product_updates", column)
