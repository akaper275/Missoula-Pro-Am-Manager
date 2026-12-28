"""Add lease columns to shadow_settlement_outbox for lock-free HTTP delivery.

Revision ID: b7c8d9e0f1a2
Revises: a6b7c8d9e0f1
Create Date: 2026-12-27

Allows deliver_shadow_settlement_outbox to commit a short-lived claim lease
before making outbound HTTP calls, eliminating open PostgreSQL transactions
and row locks across network I/O while preserving concurrent safety and
crash recovery.
"""

from alembic import op
import sqlalchemy as sa


revision = "b7c8d9e0f1a2"
down_revision = "a6b7c8d9e0f1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "shadow_settlement_outbox",
        sa.Column("lease_token", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "shadow_settlement_outbox",
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
    )


def downgrade():
    op.drop_column("shadow_settlement_outbox", "lease_expires_at")
    op.drop_column("shadow_settlement_outbox", "lease_token")
