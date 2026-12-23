"""Enroll pre-deadline interactive placements that still await a callback."""

from alembic import op

revision = "68d28d77bef4"
down_revision = "7e1dc99f8b32"
branch_labels = None
depends_on = None


def upgrade():
    # Only the former interactive sweep's explicitly marked attempts. Give
    # these legacy runs one last grace period without parsing arbitrary JSON
    # as timestamps. Already enrolled calls retain their existing deadline.
    op.execute("""
        UPDATE workflow_runs
           SET voice_recovery_at = now() + interval '20 minutes'
         WHERE is_completed IS FALSE
           AND campaign_id IS NULL AND voice_recovery_at IS NULL
           AND state = 'initialized' AND call_type = 'outbound'
           AND gathered_context ->> 'call_id' IS NULL
           AND gathered_context ->> 'call_initiation_uncertain' = 'true'
           AND gathered_context ->> 'call_recovery_token' IS NOT NULL
           AND logs ->> 'outbound_uncertain_at' IS NOT NULL
    """)


def downgrade():
    # Deadlines can have been renewed by live workers since the upgrade.
    pass
