"""Temps de jeu d'un joueur QUAND IL EST TITULAIRE (28/12/2026).

La cote sans remplacant suppose que le joueur debute. La moyenne de tous ses
matchs, entrees en jeu comprises, le comptait comme un joueur a mi-temps et
donnait une cote sans sub trop haute. Mesures : outputs/2026-12-28-cotes-sans-sub.md.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Bzzoiro ne dit pas toujours qui a debute : au-dela de la mi-temps, 97 % des
# remplacants sont ecartes et 96 % des titulaires gardes.
MINUTES_MIN_TITULAIRE = 46
# Rappel vers la moyenne des titulaires de la meme famille de poste, en matchs.
RAPPEL_MATCHS = 2.0
MINUTES_FAMILLE = {"DEF": 82.0, "MIL": 76.0, "ATT": 70.0, "GK": 90.0}


def minutes_titulaire(famille: str, total: float, matchs: int) -> float:
    """Minutes attendues d'un titulaire : ses `matchs` debutes cette saison
    (`total` minutes, 90 au plus par match), ramenes vers son poste."""
    return (total + RAPPEL_MATCHS * MINUTES_FAMILLE[famille]) / (matchs + RAPPEL_MATCHS)


async def poser_minutes_titulaire(db: AsyncSession, players: list[dict[str, Any]]) -> None:
    """Pose `minutes_titulaire` et `minutes_saison` sur chaque dict joueur.

    Toute defaillance est avalee : le calcul retombe alors sur la moyenne de
    tous les matchs.
    """
    ids = [p["player_id"] for p in players if p.get("player_id")]
    if not ids:
        return
    from app.models.bzzoiro import BzzEvent, BzzPlayerMatchStat
    from app.pricing.team_xg import _famille
    from app.services.season_service import current_season, season_start

    stat = BzzPlayerMatchStat
    try:
        saison = await current_season(db)
        debut = datetime.combine(season_start(saison), time.min, tzinfo=UTC) - timedelta(days=31)
        requete = (
            select(
                stat.player_api_id,
                func.sum(func.least(stat.minutes_played, 90)),
                func.count(),
            )
            .join(BzzEvent, BzzEvent.api_id == stat.event_api_id)
            .where(
                stat.player_api_id.in_(ids),
                stat.minutes_played >= MINUTES_MIN_TITULAIRE,
                BzzEvent.event_date >= debut,
                BzzEvent.event_date < datetime.now(UTC),
            )
            .group_by(stat.player_api_id)
        )
        # Point de sauvegarde : un echec ici ne doit pas bloquer la suite du calcul.
        async with db.begin_nested():
            debutes = {pid: (float(t), int(n)) for pid, t, n in (await db.execute(requete)).all()}
    except Exception as exc:
        logger.warning(
            "Temps de jeu des titulaires indisponible, repli sur la moyenne : %s: %s",
            type(exc).__name__, exc,
        )
        return
    for p in players:
        total, matchs = debutes.get(p.get("player_id"), (0.0, 0))
        # Temps de jeu de la saison en cours seulement : 0 si ses stats sont anciennes.
        p["minutes_saison"] = (p.get("minutes_played") or 0) if p.get("stats_season") == saison else 0
        p["minutes_titulaire"] = minutes_titulaire(_famille(p.get("position")), total, matchs)
