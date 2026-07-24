"""Expand article author for multi-author feeds.

Revision ID: 20260715_02
Revises: 20260715_01
"""
from alembic import op
import sqlalchemy as sa

revision = "20260715_02"
down_revision = "20260715_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("articles", "author", existing_type=sa.String(100), type_=sa.String(200))


def downgrade() -> None:
    op.alter_column("articles", "author", existing_type=sa.String(200), type_=sa.String(100))
