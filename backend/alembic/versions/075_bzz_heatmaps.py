"""Heatmaps Bzzoiro par joueur et par match.

Revision ID: 075
Revises: 074
Create Date: 2026-12-30
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "075"
down_revision: str | None = "074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bzz_heatmaps",
        sa.Column("event_api_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("player_api_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("team_api_id", sa.Integer(), nullable=True),
        sa.Column("minutes_played", sa.Integer(), nullable=True),
        sa.Column("points", postgresql.JSONB(), nullable=False),
    )
    op.create_index("ix_bzz_heatmaps_player_api_id", "bzz_heatmaps", ["player_api_id"])
    op.create_table(
        "bzz_heatmap_lectures",
        sa.Column("event_api_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("lu_le", sa.DateTime(timezone=True), nullable=False),
        sa.Column("joueurs", sa.Integer(), nullable=False),
        sa.Column("tentatives", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("bzz_heatmap_lectures")
    op.drop_index("ix_bzz_heatmaps_player_api_id", table_name="bzz_heatmaps")
    op.drop_table("bzz_heatmaps")
