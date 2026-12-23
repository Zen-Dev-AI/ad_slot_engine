"""Makegood offers.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-23
"""

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE booking.makegood_offers (
            id uuid PRIMARY KEY,
            preempted_spot_id uuid NOT NULL REFERENCES booking.spots,
            hold_id uuid NOT NULL UNIQUE REFERENCES booking.holds,
            status text NOT NULL DEFAULT 'offered'
                CHECK (status IN ('offered', 'accepted', 'rejected', 'expired')),
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE UNIQUE INDEX makegood_offers_open
            ON booking.makegood_offers (preempted_spot_id) WHERE status = 'offered';
        CREATE INDEX makegood_offers_spot ON booking.makegood_offers (preempted_spot_id);
        CREATE INDEX makegood_offers_status ON booking.makegood_offers (status, id);
        GRANT SELECT, INSERT, UPDATE (status) ON booking.makegood_offers TO ads_app;
    """)
    # The table is live by now, so its index is built without blocking writes.
    with op.get_context().autocommit_block():
        op.execute("""
            CREATE INDEX CONCURRENTLY spots_preempted ON booking.spots (airs_at)
            WHERE status = 'preempted'
        """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY booking.spots_preempted")
    op.execute("DROP TABLE booking.makegood_offers")
