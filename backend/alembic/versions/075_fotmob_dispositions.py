"""Dispositions FotMob : fotmob_matches, fotmob_lineups, fotmob_players.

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


def _dates() -> list[sa.Column]:
    return [
        sa.Column(c, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
        for c in ("created_at", "updated_at")
    ]


def upgrade() -> None:
    op.create_table(
        "fotmob_matches",
        sa.Column("fixture_id", sa.Integer(),
                  sa.ForeignKey("fixtures.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("match_id", sa.Integer(), nullable=False, unique=True),
        sa.Column("page_url", sa.String(300), nullable=False),
        sa.Column("etat", sa.String(10), nullable=False, server_default="suivi"),
        sa.Column("lu_utc", sa.DateTime(timezone=True), nullable=True),
        *_dates(),
    )
    op.create_table(
        "fotmob_lineups",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("fixture_id", sa.Integer(),
                  sa.ForeignKey("fixtures.id", ondelete="CASCADE"), nullable=False),
        sa.Column("is_home", sa.Boolean(), nullable=False),
        sa.Column("lineup_type", sa.String(10), nullable=False),
        sa.Column("formation", sa.String(20), nullable=True),
        sa.Column("players", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("first_seen_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_utc", sa.DateTime(timezone=True), nullable=False),
        *_dates(),
    )
    op.create_index("ix_fotmob_lineups_fixture_id", "fotmob_lineups", ["fixture_id"])
    op.create_table(
        "fotmob_players",
        sa.Column("fotmob_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("player_api_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        *_dates(),
    )
    op.create_index("ix_fotmob_players_player_api_id", "fotmob_players", ["player_api_id"])


def downgrade() -> None:
    op.drop_table("fotmob_players")
    op.drop_table("fotmob_lineups")
    op.drop_table("fotmob_matches")
