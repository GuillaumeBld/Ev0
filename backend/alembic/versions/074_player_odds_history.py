"""Historique des cotes joueur : player_odds_history.

Revision ID: 074
Revises: 073
Create Date: 2026-12-24

player_odds_snapshots écrase chaque cote par la suivante. Pour juger un pari
sur la cote de clôture et mesurer le retard des books (après les compos, entre
books), on garde chaque changement.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "074"
down_revision: str | None = "073"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "player_odds_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("fixture_id", sa.Integer(), sa.ForeignKey("fixtures.id"), nullable=False),
        sa.Column("bookmaker", sa.String(30), nullable=False),
        sa.Column("market_type", sa.String(20), nullable=False),
        sa.Column("player_name", sa.String(200), nullable=False),
        sa.Column("player_api_id", sa.Integer(), nullable=True),
        sa.Column("variant", sa.String(10), nullable=False),
        sa.Column("odds", sa.Float(), nullable=False),
        sa.Column("seen_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_player_odds_history_fixture_id", "player_odds_history", ["fixture_id"])
    op.create_index(
        "ix_player_odds_history_selection", "player_odds_history",
        ["fixture_id", "player_api_id", "market_type", "seen_utc"],
    )
    # Point de départ : la cote en place aujourd'hui (pour un match passé,
    # c'est sa dernière cote vue). Sans elle, une cote qui ne bouge plus
    # n'apparaîtrait jamais dans l'historique.
    op.execute(
        """
        INSERT INTO player_odds_history
            (fixture_id, bookmaker, market_type, player_name, player_api_id,
             variant, odds, seen_utc)
        SELECT fixture_id, bookmaker, market_type, player_name, player_api_id,
               variant, odds, scraped_at
        FROM player_odds_snapshots
        """
    )


def downgrade() -> None:
    op.drop_index("ix_player_odds_history_selection", table_name="player_odds_history")
    op.drop_index("ix_player_odds_history_fixture_id", table_name="player_odds_history")
    op.drop_table("player_odds_history")
