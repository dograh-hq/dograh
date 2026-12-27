"""Let a workflow have a share card alongside its website widget."""

import sqlalchemy as sa
from alembic import op

revision = "7c2e9a41d6b3"
down_revision = "c143b2e4a81f"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "embed_tokens",
        sa.Column("kind", sa.String(16), nullable=False, server_default="widget"),
    )
    op.drop_index("uq_embed_tokens_active_workflow", table_name="embed_tokens")
    op.create_index(
        "uq_embed_tokens_active_workflow_kind",
        "embed_tokens",
        ["workflow_id", "kind"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )


def downgrade():
    # Without the column a card would be indistinguishable from a widget secret,
    # and could collide with the one active secret the old index allows. Deleting
    # cards breaks links people already shared, so that is left to the operator.
    cards = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM embed_tokens WHERE kind = 'card'")
    )
    if cards:
        raise ValueError(
            f"Cannot downgrade while {cards} share cards exist. "
            "Delete the embed_tokens rows with kind 'card' first."
        )
    op.drop_index("uq_embed_tokens_active_workflow_kind", table_name="embed_tokens")
    op.create_index(
        "uq_embed_tokens_active_workflow",
        "embed_tokens",
        ["workflow_id"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    op.drop_column("embed_tokens", "kind")
