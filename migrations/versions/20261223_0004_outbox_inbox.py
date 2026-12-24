"""Outbox and inbox.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-23
"""

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE booking.outbox (
            id uuid PRIMARY KEY,
            type text NOT NULL,
            event jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            published_at timestamptz
        );
        CREATE INDEX outbox_unpublished ON booking.outbox (id)
            WHERE published_at IS NULL;
        CREATE INDEX outbox_published ON booking.outbox (published_at)
            WHERE published_at IS NOT NULL;

        CREATE TABLE booking.inbox (
            consumer text NOT NULL,
            message_id uuid NOT NULL,
            received_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (consumer, message_id)
        );
        CREATE INDEX inbox_received ON booking.inbox (received_at);

        GRANT SELECT, INSERT, DELETE, UPDATE (published_at)
            ON booking.outbox TO ads_app;
        GRANT SELECT, INSERT, DELETE ON booking.inbox TO ads_app;
    """)


def downgrade() -> None:
    op.execute("DROP TABLE booking.inbox, booking.outbox")
