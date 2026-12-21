"""Overlay library: images per overlay type, with one default per type.

Revision ID: 0002_overlay_assets
Revises: 0001_initial
Create Date: 2026-12-21 10:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_overlay_assets"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "overlay_assets",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("overlay_type", sa.String(32)),
        sa.Column("name", sa.String(255)),
        sa.Column("filename", sa.String(255)),
        sa.Column("width", sa.Integer),
        sa.Column("height", sa.Integer),
        sa.Column("sha256", sa.String(64)),
        sa.Column("builtin", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("is_default", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.now()),
    )
    op.create_index("ix_overlay_assets_overlay_type", "overlay_assets", ["overlay_type"])


def downgrade() -> None:
    op.drop_table("overlay_assets")
