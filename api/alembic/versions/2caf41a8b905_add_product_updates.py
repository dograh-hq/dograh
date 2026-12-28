"""Product updates shared across workspaces."""

import sqlalchemy as sa
from alembic import op

revision = "2caf41a8b905"
down_revision = "b948ac71f2ce"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "product_updates",
        # IDs 1 and 2 belong to the launch catalog, including offline copies.
        sa.Column("id", sa.Integer(), sa.Identity(start=3), primary_key=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("category", sa.String(20), nullable=False),
        sa.Column("youtube_id", sa.String(11)),
        sa.Column("docs_url", sa.Text()),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True)),
    )


def downgrade():
    op.drop_table("product_updates")
