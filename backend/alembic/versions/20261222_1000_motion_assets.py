"""Motion art in the overlay library (animated images, video clips).

Revision ID: 0005_motion_assets
Revises: 0004_tracking_alerts
Create Date: 2026-12-22 10:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_motion_assets"
down_revision = "0004_tracking_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("overlay_assets", sa.Column("motion", sa.Boolean, nullable=False,
                                              server_default=sa.false()))
    op.add_column("overlay_assets", sa.Column("duration", sa.Float, nullable=True))
    op.add_column("overlay_assets", sa.Column("has_audio", sa.Boolean, nullable=False,
                                              server_default=sa.false()))
    op.add_column("overlay_assets", sa.Column("poster", sa.String(255), nullable=True))


def downgrade() -> None:
    for col in ("poster", "has_audio", "duration", "motion"):
        op.drop_column("overlay_assets", col)
