"""Zones de touches de balle par joueur et par match (heatmaps Bzzoiro).

Donnee d'apres match : ou le joueur a reellement joue. Sert a mesurer son role
habituel et ses changements de poste (modele Gamma). N'entre dans aucune cote.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class BzzHeatmap(Base):
    """Les touches d'un joueur dans un match.

    Sans cle etrangere vers bzz_players : un joueur encore inconnu d'Ev0 ne
    doit pas faire perdre sa heatmap.
    """

    __tablename__ = "bzz_heatmaps"

    event_api_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    player_api_id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, index=True
    )
    team_api_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    minutes_played: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # [[x, y], ...] sur 0-100. x : de son but au but adverse. y : de la ligne
    # de touche gauche a la droite, dans le sens de l'attaque de l'equipe.
    points: Mapped[list] = mapped_column(JSONB)


class BzzHeatmapLecture(Base):
    """Suivi : quels matchs ont ete lus, et avec quel resultat."""

    __tablename__ = "bzz_heatmap_lectures"

    event_api_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    lu_le: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    joueurs: Mapped[int] = mapped_column(Integer)
    tentatives: Mapped[int] = mapped_column(Integer)
