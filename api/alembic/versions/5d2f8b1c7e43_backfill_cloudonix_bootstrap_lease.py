"""Carry completed Cloudonix provisioning over to its own bootstrap lease.

Managed telephony now has one lease per provider
(``MANAGED_TELEPHONY_BOOTSTRAP:<provider>``). Before, ``ORGANIZATION_BOOTSTRAP``
was completed only once the managed Cloudonix configuration existed, so every
organization that completed it has had Cloudonix provisioned. Without this
backfill each of them would provision Cloudonix again on its next request,
recreating the configuration in workspaces that deliberately removed it.

Plivo gets no backfill on purpose: existing hosted organizations should
receive it on their next request once it is enabled.
"""

from alembic import op

revision = "5d2f8b1c7e43"
down_revision = "7382d3120bcd"
branch_labels = None
depends_on = None

CLOUDONIX_LEASE = "MANAGED_TELEPHONY_BOOTSTRAP:cloudonix"


def upgrade() -> None:
    op.execute(
        f"""
        INSERT INTO organization_configurations
            (organization_id, key, value, created_at, updated_at)
        SELECT organization_id, '{CLOUDONIX_LEASE}',
               '{{"status": "completed"}}'::json, now(), now()
        FROM organization_configurations
        WHERE key = 'ORGANIZATION_BOOTSTRAP'
          AND value->>'status' = 'completed'
        ON CONFLICT ON CONSTRAINT _organization_key_uc DO NOTHING
        """
    )


def downgrade() -> None:
    # Leases taken after the upgrade are indistinguishable from backfilled
    # ones; leaving them is harmless to the previous code, which ignores them.
    pass
