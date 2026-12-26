"""Track the Stack invitation associated with an emailed workspace invitation.

Revision ID: 23d1c472b8ef
Revises: a7c4e9d2b1f0
"""

import sqlalchemy as sa
from alembic import op

revision = "23d1c472b8ef"
down_revision = "a7c4e9d2b1f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "organization_invitations",
        sa.Column("stack_invitation_id", sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("organization_invitations", "stack_invitation_id")
