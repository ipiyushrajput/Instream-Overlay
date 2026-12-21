"""Initial schema: channels, overlays, sessions, overlay_deliveries.

The baseline is today's schema exactly as app.db declared it for create_all, so a
database that create_all built is stamped at this revision (app.migrate) rather than
re-created.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-07 09:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channels",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(255)),
        sa.Column("master_url", sa.Text),
        sa.Column("data", sa.Text),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.now()),
    )
    op.create_table(
        "overlays",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("channel_id", sa.String(64)),
        sa.Column("data", sa.Text),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.now()),
    )
    op.create_index("ix_overlays_channel_id", "overlays", ["channel_id"])
    op.create_table(
        "sessions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("channel_id", sa.String(64)),
        sa.Column("session_start", sa.DateTime),
        sa.Column("user_agent", sa.Text),
        sa.Column("remote_ip", sa.String(64)),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.now()),
    )
    op.create_index("ix_sessions_channel_id", "sessions", ["channel_id"])
    op.create_table(
        "overlay_deliveries",
        sa.Column("overlay_id", sa.String(64), primary_key=True),
        sa.Column("channel_id", sa.String(64)),
        sa.Column("overlay_type", sa.String(32)),
        sa.Column("segments", sa.Integer),
        sa.Column("status", sa.String(16)),
        sa.Column("delivered_at", sa.DateTime, server_default=sa.func.now()),
    )
    op.create_index("ix_overlay_deliveries_channel_id", "overlay_deliveries", ["channel_id"])


def downgrade() -> None:
    op.drop_table("overlay_deliveries")
    op.drop_table("sessions")
    op.drop_table("overlays")
    op.drop_table("channels")
