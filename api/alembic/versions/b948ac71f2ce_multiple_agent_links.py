"""Allow independently revocable links while keeping a single active widget."""

import sqlalchemy as sa
from alembic import op

revision = "b948ac71f2ce"
down_revision = "7c2e9a41d6b3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "uq_embed_tokens_active_widget",
        "embed_tokens",
        ["workflow_id"],
        unique=True,
        postgresql_where=sa.text("is_active AND kind = 'widget'"),
    )
    op.drop_index("uq_embed_tokens_active_workflow_kind", table_name="embed_tokens")
    # Preserve existing URLs and their original access limits.
    op.execute("UPDATE embed_tokens SET kind = 'share' WHERE kind = 'card'")


def downgrade():
    # Old versions return the entire settings blob to visitors. Never expose
    # private link names or context by converting new links to legacy cards.
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM embed_tokens WHERE kind = 'share' "
            "AND (settings->>'name' IS NOT NULL OR settings->'context' IS NOT NULL))"
        )
    ):
        raise ValueError("Remove named share links before downgrading to share cards.")
    op.execute("UPDATE embed_tokens SET kind = 'card' WHERE kind = 'share'")
    op.create_index(
        "uq_embed_tokens_active_workflow_kind",
        "embed_tokens",
        ["workflow_id", "kind"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    op.drop_index("uq_embed_tokens_active_widget", table_name="embed_tokens")
