"""Poste reel des joueurs, lu dans les positions moyennes des matchs joues.

La fiche Bzzoiro ne connait que G/D/M/F : un ailier, un meneur de jeu et une
sentinelle y sont tous « M », un lateral et un central tous « D ». Or le repli
des joueurs manquant de donnees part du poste : un meneur (0,24 xG/90) y
recevait la meme base qu'une sentinelle (0,07).

`bzz_events.average_positions` donne la position moyenne de chaque joueur a
chaque match (x : profondeur, y : largeur, sur 100). On la rapporte a la
moyenne de ses coequipiers, ce qui neutralise un match subi ou domine.

Couverture : les cinq grands championnats (les seuls dont la fiche match est
ingeree). Ailleurs, le poste F/M/D reste la reference.

Verifie le 23/12/2026 hors echantillon (reglage aout-novembre, verification du
22/11 au 23/12) : meilleure prevision des buteurs et des passeurs sur les deux
periodes que le repli F/M/D.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Derniers matchs de l'equipe lus : assez pour stabiliser, assez peu pour
# suivre un repositionnement.
NB_MATCHS = 12
# Sous ce nombre de ballons joues, la position moyenne d'un entrant est du bruit.
MIN_TOUCHES = 20
MIN_JOUEURS = 8

# Rythmes moyens mesures par poste reel : saison 2026-27 jusqu'au 21/11,
# cinq grands championnats et C1 (environ 10 000 matchs-joueurs de 90 min).
PRIOR_XG_REEL: dict[str, float] = {
    "avant_centre": 0.441, "attaquant_cote": 0.260, "meneur": 0.236, "ailier": 0.188,
    "milieu": 0.102, "sentinelle": 0.070, "lateral": 0.059, "central": 0.055,
}
PRIOR_XA_REEL: dict[str, float] = {
    "avant_centre": 0.110, "attaquant_cote": 0.166, "meneur": 0.173, "ailier": 0.188,
    "milieu": 0.115, "sentinelle": 0.076, "lateral": 0.085, "central": 0.033,
}


def poste_reel(famille: str, profondeur: float, ecart_axe: float) -> str | None:
    """Poste reel depuis la famille Bzzoiro (D/M/F), la profondeur relative a
    l'equipe et la distance a l'axe."""
    if famille == "D":
        return "central" if ecart_axe < 20 and profondeur < 0 else "lateral"
    if famille == "M":
        if ecart_axe >= 17 and profondeur > 2:
            return "ailier"
        if profondeur > 4:
            return "meneur"
        return "milieu" if profondeur > -3 else "sentinelle"
    if famille == "F":
        return "attaquant_cote" if ecart_axe >= 17 else "avant_centre"
    return None


def postes_depuis_positions(matchs: list[list[dict[str, Any]]]) -> dict[int, str]:
    """{joueur: poste reel} depuis les positions moyennes d'une equipe, un
    element de `matchs` par match."""
    releves: dict[int, list[tuple[float, float]]] = defaultdict(list)
    famille: dict[int, str] = {}
    for joueurs in matchs:
        champ = [
            j for j in joueurs or []
            if (j.get("n") or 0) >= MIN_TOUCHES and j.get("pos") != "G"
            and j.get("x") is not None and j.get("y") is not None and j.get("player_id")
        ]
        if len(champ) < MIN_JOUEURS:
            continue
        x_equipe = sum(j["x"] for j in champ) / len(champ)
        for j in champ:
            pid = int(j["player_id"])
            releves[pid].append((j["x"] - x_equipe, abs(j["y"] - 50.0)))
            famille.setdefault(pid, j.get("pos") or "")
    out: dict[int, str] = {}
    for pid, v in releves.items():
        poste = poste_reel(
            famille[pid], sum(a for a, _ in v) / len(v), sum(b for _, b in v) / len(v),
        )
        if poste is not None:
            out[pid] = poste
    return out


async def poser_postes_reels(
    db: AsyncSession, players: list[dict[str, Any]], bzz_team_id: int | None,
) -> None:
    """Pose `poste_reel` sur chaque dict joueur dont la position est connue.

    Toute defaillance est avalee : sans poste reel, le repli F/M/D s'applique.
    """
    if not players or bzz_team_id is None:
        return
    from app.models.bzzoiro import BzzEvent

    try:
        rows = (await db.execute(
            select(BzzEvent.home_team_api_id, BzzEvent.average_positions)
            .where(
                or_(
                    BzzEvent.home_team_api_id == bzz_team_id,
                    BzzEvent.away_team_api_id == bzz_team_id,
                ),
                BzzEvent.status == "finished",
                # JSONB : `null` au sens JSON n'est pas NULL au sens SQL.
                BzzEvent.average_positions["home"].is_not(None),
            )
            .order_by(BzzEvent.event_date.desc())
            .limit(NB_MATCHS)
        )).all()
        postes = postes_depuis_positions([
            (positions or {}).get("home" if home == bzz_team_id else "away") or []
            for home, positions in rows
        ])
    except Exception as exc:
        logger.warning(
            "Postes reels indisponibles pour le club %s, repli F/M/D : %s: %s",
            bzz_team_id, type(exc).__name__, exc,
        )
        return
    for p in players:
        poste = postes.get(p.get("player_id"))
        if poste is not None:
            p["poste_reel"] = poste
