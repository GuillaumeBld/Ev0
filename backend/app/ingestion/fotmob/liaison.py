"""Relier un match et des joueurs FotMob a ceux d'Ev0. Fonctions pures.

Regle commune : au moindre doute, pas de lien. Une place attribuee au mauvais
joueur fausserait sa cote sans que rien ne le montre.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.ingestion.fotmob.pages import MatchCalendrier
from app.services.player_identity import SquadPlayer, _tokens, resolve_odds_player

# Un club ne joue pas deux matchs de championnat en moins de 36 h : dans cette
# fenetre, un seul club reconnu suffit a designer le match.
FENETRE = timedelta(hours=36)

# Mots partages par trop de clubs pour en designer un.
_MOTS_COMMUNS = frozenset({
    "real", "united", "city", "club", "sporting", "athletic", "deportivo", "racing",
    "olympique", "stade", "union", "royal", "town", "rovers", "county", "wanderers",
    "sport", "sports", "calcio", "foot", "football", "saint", "san", "fsv", "vfb", "vfl",
    "tsg", "spor", "jong", "national", "albion", "borussia", "paris",
})


@dataclass(frozen=True)
class ClubEv0:
    """Un club d'un match Ev0, sous tous les noms qu'on lui connait."""

    noms: tuple[str, ...]


@dataclass(frozen=True)
class MatchEv0:
    fixture_id: int
    kickoff: datetime
    home: ClubEv0
    away: ClubEv0


def _proximite(nom: str, club: ClubEv0) -> int:
    """3 : nom identique ; 2 : un mot distinctif commun ; 0 : rien."""
    mots = _tokens(nom)
    meilleur = 0
    for autre in club.noms:
        a = _tokens(autre)
        if mots and mots == a:
            return 3
        communs = {m for m in set(mots) & set(a) if len(m) > 3 and m not in _MOTS_COMMUNS}
        if communs:
            meilleur = 2
    return meilleur


def relier_matchs(
    fixtures: Iterable[MatchEv0], calendrier: Iterable[MatchCalendrier],
) -> dict[int, MatchCalendrier]:
    """{fixture_id: match FotMob}, au sein d'UN championnat.

    Garde la seule affiche qui ressemble le plus ; une egalite ne donne rien.
    Un match FotMob ne sert qu'une fois.
    """
    calendrier = list(calendrier)
    out: dict[int, MatchCalendrier] = {}
    pris: dict[int, list[int]] = {}
    for f in fixtures:
        notes = []
        for m in calendrier:
            if abs(m.kickoff - f.kickoff) > FENETRE:
                continue
            note = _proximite(m.home, f.home) + _proximite(m.away, f.away)
            if note:
                notes.append((note, m))
        if not notes:
            continue
        haut = max(n for n, _ in notes)
        meilleurs = [m for n, m in notes if n == haut]
        if len(meilleurs) == 1:
            out[f.fixture_id] = meilleurs[0]
            pris.setdefault(meilleurs[0].match_id, []).append(f.fixture_id)
    for ids in pris.values():
        if len(ids) > 1:
            for i in ids:
                del out[i]
    return out


@dataclass(frozen=True)
class JoueurEv0:
    api_id: int
    name: str
    shirt: int | None = None


def relier_joueurs(
    joueurs: list[dict[str, Any]], effectif: list[JoueurEv0],
    connus: dict[int, int] | None = None,
) -> list[dict[str, Any]]:
    """Copie des joueurs FotMob, chacun avec `player_api_id` (None si inconnu).

    `connus` : liens deja etablis {fotmob_id: api_id}. Ensuite le nom, contre
    le seul effectif du club ; enfin un mot du nom ET le meme maillot. Deux
    joueurs relies a la meme personne perdent tous deux leur lien.
    """
    connus = connus or {}
    squad = [SquadPlayer(api_id=p.api_id, name=p.name) for p in effectif]
    ids: list[int | None] = []
    for j in joueurs:
        pid = connus.get(j["fotmob_id"])
        if pid is None:
            pid = resolve_odds_player(j["name"], squad)
        if pid is None and j.get("shirt") is not None:
            mots = {m for m in _tokens(j["name"]) if len(m) > 2}
            memes = [
                p.api_id for p in effectif
                if p.shirt == j["shirt"] and mots & set(_tokens(p.name))
            ]
            pid = memes[0] if len(memes) == 1 else None
        ids.append(pid)
    return [
        {**j, "player_api_id": pid if pid is not None and ids.count(pid) == 1 else None}
        for j, pid in zip(joueurs, ids, strict=True)
    ]
