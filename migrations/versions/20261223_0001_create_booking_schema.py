"""Create the booking schema.

Revision ID: 0001
Revises:
Create Date: 2026-12-23
"""

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA booking")


def downgrade() -> None:
    op.execute("DROP SCHEMA booking")
