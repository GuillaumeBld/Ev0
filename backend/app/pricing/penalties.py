"""Qui tire les penalties : estime depuis les penalties deja tires (23/12/2026).

Bzzoiro ne donne pas de tireur designe. La carte des tirs dit qui a tire chaque
penalty (marque ou manque) la ou elle existe ; ailleurs, on estime la
probabilite d'un penalty depuis la ligne du joueur dans le match : un penalty
vaut 0,788 de xG, donc aucun match sous ce xG n'en contient.

Mesures : outputs/2026-12-23-penalties.md.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

XG_PENALTY = 0.788
CONVERSION_PENALTY = 0.80
# Part du xG d'equipe qui vient des penalties (302 penalties, 1 086 matchs).
PART_XG_PENALTY = 0.08
DEMI_VIE_JOURS = 200.0
FENETRE_JOURS = 900
# Poids, en penalties, de l'a priori « le meilleur buteur du onze tire ».
POIDS_A_PRIORI = 0.6
EXPOSANT_A_PRIORI = 1.5
PROBA_MIN = 0.15
# Au-dela, le joueur est affiche comme tireur.
SEUIL_TIREUR = 0.5


def proba_penalty(xg: float | None, tirs: int | None, buts: int | None, cadres: int | None) -> float:
    """Probabilite que le joueur ait tire un penalty dans un match sans carte des
    tirs (regression apprise sur 1 119 matchs de joueur a xG >= 0,788)."""
    xg, tirs = xg or 0.0, tirs or 0
    if xg < XG_PENALTY or tirs < 1:
        return 0.0
    reste = xg - XG_PENALTY
    par_autre_tir = reste / (tirs - 1) if tirs > 1 else 4.0 * reste
    z = (
        -0.394 + 1.254 * reste - 0.725 * math.log(tirs) - 0.995 * par_autre_tir
        + (2.204 if tirs == 1 and reste < 0.002 else 0.0)
        + (0.336 if (buts or 0) > 0 else 0.0) - 0.05 * (cadres or 0) / tirs
    )
    p = 1.0 / (1.0 + math.exp(-z))
    return p if p >= PROBA_MIN else 0.0


def parts_penalty(
    historique: dict[int, float], poids_but: dict[int, float], postes: set[int],
) -> dict[int, float]:
    """{joueur: probabilite de tirer le penalty}. Les `postes` totalisent 1 ; un
    joueur hors du onze recoit la part qu'il aurait en y entrant."""
    a_priori = {i: max(w, 0.0) ** EXPOSANT_A_PRIORI for i, w in poids_but.items()}
    total_prior = sum(a_priori[i] for i in postes if i in a_priori)
    if total_prior <= 0:
        return {}
    brut = {
        i: historique.get(i, 0.0) + POIDS_A_PRIORI * a / total_prior for i, a in a_priori.items()
    }
    total = sum(brut[i] for i in postes if i in brut)
    return {i: b / total if i in postes else b / (total + b) for i, b in brut.items()}


async def poser_penalties(
    db: AsyncSession, players: list[dict[str, Any]], maintenant: datetime | None = None,
) -> None:
    """Pose `pen_historique` (penalties tires, ponderes par anciennete) et retire
    ceux de la saison en cours du rythme de jeu ouvert.

    Toute defaillance est avalee : sans historique, l'a priori s'applique.
    """
    ids = [p["player_id"] for p in players if p.get("player_id")]
    if not ids:
        return
    from app.models.bzzoiro import BzzEvent, BzzPlayerMatchStat
    from app.services.season_service import current_season, season_start

    maintenant = maintenant or datetime.now(UTC)
    stat = BzzPlayerMatchStat
    try:
        saison = await current_season(db)
        debut = datetime.combine(season_start(saison), time.min, tzinfo=UTC) - timedelta(days=31)
        requete = (
            select(
                stat.player_api_id, BzzEvent.event_date, stat.expected_goals,
                stat.total_shots, stat.goals, stat.shots_on_target,
                func.jsonb_path_exists(BzzEvent.shotmap, cast("$[*].sit", JSONPATH)).label("carte"),
                func.jsonb_path_query_array(
                    BzzEvent.shotmap,
                    cast('$[*] ? (@.sit == "penalty").player_id', JSONPATH),
                ).label("tireurs"),
            )
            .join(BzzEvent, BzzEvent.api_id == stat.event_api_id)
            .where(
                stat.player_api_id.in_(ids),
                stat.expected_goals >= XG_PENALTY - 0.001,
                BzzEvent.event_date < maintenant,
                BzzEvent.event_date >= maintenant - timedelta(days=FENETRE_JOURS),
            )
        )
        # Point de sauvegarde : un echec ici ne doit pas bloquer la suite du calcul.
        async with db.begin_nested():
            rows = (await db.execute(requete)).all()
        historique: dict[int, float] = {}
        en_saison: dict[int, float] = {}
        for pid, date, xg, tirs, buts, cadres, carte, tireurs in rows:
            n = float((tireurs or []).count(pid)) if carte else proba_penalty(xg, tirs, buts, cadres)
            if n <= 0:
                continue
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            age = (maintenant - date).total_seconds() / 86400.0
            historique[pid] = historique.get(pid, 0.0) + n * 0.5 ** (age / DEMI_VIE_JOURS)
            if date >= debut:
                en_saison[pid] = en_saison.get(pid, 0.0) + n
    except Exception as exc:
        logger.warning(
            "Historique des penalties indisponible, repli sur l'a priori : %s: %s",
            type(exc).__name__, exc,
        )
        return
    for p in players:
        pid = p.get("player_id")
        p["pen_historique"] = historique.get(pid, 0.0)
        if p.get("stats_season") == saison:
            retirer_penalties_saison(p, en_saison.get(pid, 0.0))


def retirer_penalties_saison(p: dict[str, Any], n: float) -> None:
    """Rythme de jeu ouvert : la saison en cours sans ses `n` penalties."""
    # Meme denominateur que le rythme : toute la saison des qu'une part n'est pas
    # mesuree en xG (cf. _player_dict_from_merged), sinon les minutes mesurees.
    total = p.get("minutes_played") or 0
    minutes = total if p.get("part_non_mesuree") else (p.get("minutes_xg") or total)
    if n <= 0 or minutes <= 0:
        return
    p["pen_xg_saison"] = XG_PENALTY * n
    par_90 = 90.0 * p["pen_xg_saison"] / minutes
    for cle in ("npxg_per_90", "xg_per_90"):
        # Jamais 0 : un rythme nul ferait croire a une stat absente.
        p[cle] = max(1e-6, (p.get(cle) or 0.0) - par_90)
    if p.get("goals_total") is not None:
        p["goals_total"] = max(0.0, p["goals_total"] - CONVERSION_PENALTY * n)
