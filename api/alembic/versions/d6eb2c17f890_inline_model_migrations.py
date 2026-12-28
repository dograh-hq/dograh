"""Journal agent model conversion separately from the deployment's schema step."""

import sqlalchemy as sa
from alembic import op

revision = "d6eb2c17f890"
down_revision = "730021addaf1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "inline_model_migrations",
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("journal", sa.JSON(), nullable=False),
        sa.Column("issues", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM inline_model_migrations WHERE journal::text <> '{}')"
        )
    ):
        raise ValueError("Undo agent model migration journals before downgrading.")
    op.drop_table("inline_model_migrations")
