"""Automation rules and detected ad breaks.

Revision ID: 0003_rules_ad_breaks
Revises: 0002_overlay_assets
Create Date: 2026-12-21 12:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_rules_ad_breaks"
down_revision = "0002_overlay_assets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "overlay_rules",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("channel_id", sa.String(64)),
        sa.Column("data", sa.Text),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.now()),
    )
    op.create_index("ix_overlay_rules_channel_id", "overlay_rules", ["channel_id"])
    op.create_table(
        "ad_breaks",
        sa.Column("id", sa.String(96), primary_key=True),
        sa.Column("channel_id", sa.String(64)),
        sa.Column("start_pdt", sa.DateTime),
        sa.Column("end_pdt", sa.DateTime, nullable=True),
        sa.Column("source", sa.String(64)),
        sa.Column("planned_duration", sa.Float, nullable=True),
        sa.Column("closed_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.now()),
    )
    op.create_index("ix_ad_breaks_channel_id", "ad_breaks", ["channel_id"])


def downgrade() -> None:
    op.drop_table("ad_breaks")
    op.drop_table("overlay_rules")
