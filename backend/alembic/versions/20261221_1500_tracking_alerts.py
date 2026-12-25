"""Delivery tracking and alerts.

Revision ID: 0004_tracking_alerts
Revises: 0003_rules_ad_breaks
Create Date: 2026-12-21 15:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import LONGTEXT

revision = "0004_tracking_alerts"
down_revision = "0003_rules_ad_breaks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "overlay_tracking",
        sa.Column("overlay_id", sa.String(64), primary_key=True),
        sa.Column("channel_id", sa.String(64)),
        sa.Column("aired_at", sa.DateTime, nullable=True),
        sa.Column("data", sa.Text().with_variant(LONGTEXT(), "mysql")),
        sa.Column("updated_at", sa.DateTime, server_default=sa.func.now()),
    )
    op.create_index("ix_overlay_tracking_channel_id", "overlay_tracking", ["channel_id"])
    op.create_index("ix_overlay_tracking_aired_at", "overlay_tracking", ["aired_at"])
    op.create_table(
        "alerts",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("channel_id", sa.String(64)),
        sa.Column("at", sa.DateTime),
        sa.Column("kind", sa.String(32)),
        sa.Column("severity", sa.String(16)),
        sa.Column("overlay_id", sa.String(64), nullable=True),
        sa.Column("message", sa.Text),
    )
    op.create_index("ix_alerts_channel_id", "alerts", ["channel_id"])
    op.create_index("ix_alerts_at", "alerts", ["at"])


def downgrade() -> None:
    op.drop_table("alerts")
    op.drop_table("overlay_tracking")
