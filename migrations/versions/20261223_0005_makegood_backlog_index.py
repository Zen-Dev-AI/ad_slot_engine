"""The index behind the makegood backlog.

Alone in its revision: CONCURRENTLY can't run in a transaction, so a failure
halfway would leave the rest of the revision applied but not recorded.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-23
"""

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        # A failed CONCURRENTLY leaves an invalid index with this name behind.
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS booking.spots_preempted")
        op.execute("""
            -- squawk-ignore prefer-robust-stmts
            CREATE INDEX CONCURRENTLY spots_preempted ON booking.spots (airs_at)
            WHERE status = 'preempted'
        """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS booking.spots_preempted")
