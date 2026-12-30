"""Dispositions FotMob : ou joue chaque titulaire, avant et apres l'annonce.

Bzzoiro dit QUI joue, FotMob dit OU. Rien ici n'entre dans les cotes : ces
tables servent a mesurer, puis a alimenter, un futur modele de position.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

ETAT_SUIVI = "suivi"
ETAT_TERMINE = "termine"
# La page montre deja une autre affiche (match retour) : compo irrecuperable.
ETAT_PERDU = "perdu"


class FotmobMatch(Base, TimestampMixin):
    """Lien durable entre un match Ev0 et sa page FotMob."""

    __tablename__ = "fotmob_matches"

    fixture_id: Mapped[int] = mapped_column(
        ForeignKey("fixtures.id", ondelete="CASCADE"), primary_key=True)
    match_id: Mapped[int] = mapped_column(Integer, unique=True)
    page_url: Mapped[str] = mapped_column(String(300))
    etat: Mapped[str] = mapped_column(String(10), default=ETAT_SUIVI)
    lu_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class FotmobLineup(Base, TimestampMixin):
    """Une version de la compo d'un camp. Une compo qui change ajoute une
    ligne : on garde ce qui etait affiche, et quand."""

    __tablename__ = "fotmob_lineups"

    id: Mapped[int] = mapped_column(primary_key=True)
    fixture_id: Mapped[int] = mapped_column(
        ForeignKey("fixtures.id", ondelete="CASCADE"), index=True)
    is_home: Mapped[bool] = mapped_column(Boolean)
    lineup_type: Mapped[str] = mapped_column(String(10))  # predicted | official
    formation: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # [{fotmob_id, player_api_id, name, shirt, position_id, x, y}]
    players: Mapped[list[dict[str, Any]]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    first_seen_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FotmobPlayer(Base, TimestampMixin):
    """Lien durable entre un joueur FotMob et un joueur Atlas."""

    __tablename__ = "fotmob_players"

    fotmob_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    player_api_id: Mapped[int] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(200))
