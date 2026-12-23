"""Identifiant du joueur sortant : match_events.related_player_id.

Revision ID: 073
Revises: 072
Create Date: 2026-12-23

Un pari "ou son remplacant" se regle en suivant les changements. Le sortant
n'etait garde que par son nom abrege ; Bzzoiro donne aussi son identifiant.
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "073"
down_revision: str | None = "072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("match_events", sa.Column("related_player_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("match_events", "related_player_id")
