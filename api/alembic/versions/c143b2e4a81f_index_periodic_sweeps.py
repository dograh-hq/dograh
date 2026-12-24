"""Support text chat, due webhook and managed rental sweeps."""

import sqlalchemy as sa
from alembic import op

revision = "c143b2e4a81f"
down_revision = "68d28d77bef4"
branch_labels = None
depends_on = None

_TEXT = "idx_workflow_runs_incomplete_text"
_RENTALS = "idx_phone_numbers_open_rentals"
_DUE = "idx_webhook_deliveries_pending_due"
_PREVIOUS = "idx_webhook_deliveries_pending_scheduled"


# Keep this predicate identical in the sweep and partial index, even on
# generic plans. Older JSON documents can contain escaped NULs anywhere,
# which PostgreSQL cannot extract. Substitute only in the lookup expression.
_PHONE_JSON = r"replace(extra_metadata::text, '\u0000', '\ufffd')::json"
OPEN_NUMBER_RENTALS = f"""
    COALESCE({_PHONE_JSON} #>> '{{provider,rental,rental_id}}',
             {_PHONE_JSON} #>> '{{provider,rental,idempotency_key}}') IS NOT NULL
    AND COALESCE({_PHONE_JSON} #>> '{{provider,rental,status}}', '') NOT IN ('released', 'failed')
"""


def _drop(name, table):
    op.drop_index(name, table_name=table, postgresql_concurrently=True, if_exists=True)


def _ensure(name, table, columns, predicate):
    # A retry may find both completed and interrupted concurrent builds.
    valid = op.get_bind().scalar(
        sa.text(
            "SELECT i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
        ),
        {"table": table, "name": name},
    )
    if valid:
        return
    if valid is False:
        _drop(name, table)
    op.create_index(
        name,
        table,
        columns,
        postgresql_where=sa.text(predicate),
        postgresql_concurrently=True,
    )


def upgrade():
    with op.get_context().autocommit_block():
        _ensure(
            _TEXT,
            "workflow_runs",
            ["id"],
            "is_completed IS FALSE AND mode = 'textchat'",
        )
        _ensure(
            _RENTALS,
            "telephony_phone_numbers",
            ["telephony_configuration_id", "organization_id"],
            OPEN_NUMBER_RENTALS,
        )
        # Keep the old lookup available until the replacement is valid.
        _ensure(
            _DUE, "webhook_deliveries", ["scheduled_for", "id"], "status = 'pending'"
        )
        _drop(_PREVIOUS, "webhook_deliveries")


def downgrade():
    with op.get_context().autocommit_block():
        _ensure(
            _PREVIOUS, "webhook_deliveries", ["scheduled_for"], "status = 'pending'"
        )
        _drop(_DUE, "webhook_deliveries")
        _drop(_RENTALS, "telephony_phone_numbers")
        _drop(_TEXT, "workflow_runs")
