"""Add privacy-friendly website analytics events.

Revision ID: 20260716_01
Revises: 20260715_02
"""
from alembic import op
import sqlalchemy as sa

revision = "20260716_01"
down_revision = "20260715_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analytics_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_type", sa.String(length=30), nullable=False),
        sa.Column("path", sa.String(length=160), nullable=False),
        sa.Column("target", sa.String(length=160), nullable=True),
        sa.Column("visitor_hash", sa.String(length=64), nullable=False),
        sa.Column("session_hash", sa.String(length=64), nullable=False),
        sa.Column("referrer_host", sa.String(length=255), nullable=True),
        sa.Column("device_type", sa.String(length=20), nullable=False, server_default="unknown"),
        sa.Column("browser", sa.String(length=30), nullable=False, server_default="unknown"),
        sa.Column("occurred_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_analytics_occurred_at", "analytics_events", ["occurred_at"])
    op.create_index("idx_analytics_event_time", "analytics_events", ["event_type", "occurred_at"])
    op.create_index("idx_analytics_visitor_time", "analytics_events", ["visitor_hash", "occurred_at"])
    op.create_index("idx_analytics_session_time", "analytics_events", ["session_hash", "occurred_at"])
    op.create_index("idx_analytics_path_time", "analytics_events", ["path", "occurred_at"])


def downgrade() -> None:
    op.drop_table("analytics_events")
