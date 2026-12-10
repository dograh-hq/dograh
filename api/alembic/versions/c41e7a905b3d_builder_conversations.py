"""Builder conversations per task, and agent notes with a setup checklist.

Each earlier builder session becomes one closed conversation. Its display
transcript and title are filled in from the checkpoint the first time it is
listed, so this migration does not read checkpoint blobs.

Revision ID: c41e7a905b3d
Revises: eac3f1de7658
"""

from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c41e7a905b3d"
down_revision = "eac3f1de7658"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "workflow_builder_conversations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
        ),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "workflow_id",
            sa.Integer(),
            sa.ForeignKey("workflows.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("title", sa.String(200), nullable=False, server_default=""),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("harness_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("continued_from", sa.String(36), nullable=True),
        sa.Column("turn_trace", sa.String(64), nullable=True),
        sa.Column("start_revision", sa.String(64), nullable=True),
        sa.Column("start_definition", JSONB(), nullable=True),
        sa.Column("end_revision", sa.String(64), nullable=True),
        sa.Column("undo_definition", JSONB(), nullable=True),
        sa.Column(
            "changes", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("transcript", JSONB(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_activity_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checkpoints_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "builder_conversation_agent_idx",
        "workflow_builder_conversations",
        ["organization_id", "user_id", "workflow_id", "last_activity_at"],
    )
    op.create_index(
        "builder_conversation_retention_idx",
        "workflow_builder_conversations",
        ["closed_at"],
        postgresql_where=sa.text(
            "status = 'closed' AND checkpoints_deleted_at IS NULL"
        ),
    )
    op.create_table(
        "workflow_builder_agent_memory",
        sa.Column(
            "workflow_id",
            sa.Integer(),
            sa.ForeignKey("workflows.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
        ),
        sa.Column(
            "notes", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "checklist", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    _adopt_existing_sessions()


def _adopt_existing_sessions():
    """Turn each session that has checkpoints into a closed conversation."""
    connection = op.get_bind()
    # A thread is workflow-builder:<organisation>:<user>:<session uuid>.
    connection.execute(
        sa.text(
            """
            WITH threads AS (
                SELECT DISTINCT thread_id
                FROM checkpoints
                WHERE checkpoint_ns = ''
                  AND thread_id ~ '^workflow-builder:[0-9]+:[0-9]+:[0-9a-f-]{36}$'
            ),
            sessions AS (
                SELECT split_part(thread_id, ':', 2)::int AS organization_id,
                       split_part(thread_id, ':', 3)::int AS user_id,
                       split_part(thread_id, ':', 4) AS id
                FROM threads
            ),
            links AS (
                SELECT w.id AS workflow_id, w.organization_id,
                       kv.key AS user_key, kv.value AS session_id
                FROM workflow_definitions d
                JOIN workflows w ON w.id = d.workflow_id,
                LATERAL jsonb_each_text(
                    CASE
                        WHEN jsonb_typeof(d.extra_metadata::jsonb -> 'builder_sessions')
                             = 'object'
                        THEN d.extra_metadata::jsonb -> 'builder_sessions'
                        ELSE '{}'::jsonb
                    END
                ) kv
            ),
            activity AS (
                SELECT session_id,
                       min(created_at) AS first_at,
                       max(updated_at) AS last_at
                FROM workflow_builder_runs
                GROUP BY session_id
            )
            INSERT INTO workflow_builder_conversations (
                id, organization_id, user_id, workflow_id, harness_version,
                status, created_at, last_activity_at, closed_at
            )
            SELECT s.id, s.organization_id, s.user_id,
                   -- Only an agent of the session's own organisation, linked
                   -- for the session's own user.
                   (SELECT min(l.workflow_id) FROM links l
                    WHERE l.session_id = s.id
                      AND l.organization_id = s.organization_id
                      AND l.user_key = s.user_id::text),
                   1, 'closed',
                   COALESCE(a.first_at, now()),
                   COALESCE(a.last_at, now()),
                   now()
            FROM sessions s
            JOIN organizations o ON o.id = s.organization_id
            JOIN users u ON u.id = s.user_id
            LEFT JOIN activity a ON a.session_id = s.id
            ON CONFLICT (id) DO NOTHING
            """
        )
    )
    # Agents saved before sessions were linked carry a UUID derived from the
    # session that built them. Link those conversations to their agent.
    unlinked = connection.execute(
        sa.text(
            "SELECT id, organization_id, user_id FROM workflow_builder_conversations "
            "WHERE workflow_id IS NULL"
        )
    ).all()
    for session_id, organization_id, user_id in unlinked:
        workflow_uuid = str(
            uuid5(
                NAMESPACE_URL,
                f"dograh-builder:{organization_id}:{user_id}:{session_id}",
            )
        )
        connection.execute(
            sa.text(
                "UPDATE workflow_builder_conversations c SET workflow_id = w.id "
                "FROM workflows w WHERE c.id = :id AND w.workflow_uuid = :uuid "
                "AND w.organization_id = :organization_id"
            ),
            {
                "id": session_id,
                "uuid": workflow_uuid,
                "organization_id": organization_id,
            },
        )


def downgrade():
    op.drop_table("workflow_builder_agent_memory")
    op.drop_index(
        "builder_conversation_retention_idx",
        table_name="workflow_builder_conversations",
    )
    op.drop_index(
        "builder_conversation_agent_idx", table_name="workflow_builder_conversations"
    )
    op.drop_table("workflow_builder_conversations")
