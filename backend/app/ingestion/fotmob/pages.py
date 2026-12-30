"""Lecture des pages publiques FotMob : calendrier d'un championnat, compo d'un match.

Uniquement les pages HTML, que robots.txt autorise. Les adresses /api/ sont
interdites aux robots et protegees par un controle anti-bot : ne pas les
appeler, ne pas contourner ce controle.

La page d'une affiche porte le nom des deux clubs, pas le numero du match : une
fois le match joue, elle finit par montrer le match retour. `CompoPage.match_id`
dit de quel match elle parle ; l'appelant doit le verifier.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

BASE = "https://www.fotmob.com"

_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)

TYPE_PROBABLE = "predicted"
TYPE_OFFICIELLE = "official"


class PageIllisibleError(Exception):
    """La page n'a pas la forme attendue : FotMob a change, ou refuse."""


@dataclass(frozen=True)
class MatchCalendrier:
    match_id: int
    page_url: str
    kickoff: datetime
    home: str
    away: str
    termine: bool


@dataclass(frozen=True)
class CompoEquipe:
    nom: str
    formation: str | None
    # {fotmob_id, name, shirt, position_id, x, y} ; x : profondeur (0 = son
    # but), y : largeur, tous deux entre 0 et 1.
    joueurs: list[dict[str, Any]]


@dataclass(frozen=True)
class CompoPage:
    match_id: int
    # TYPE_PROBABLE, TYPE_OFFICIELLE, ou None quand la page n'a pas de onze du
    # jour (vide, ou « dernier onze aligne », qui n'est pas une prevision).
    type: str | None
    home: CompoEquipe | None = None
    away: CompoEquipe | None = None


def _page_props(html: str) -> dict[str, Any]:
    m = _NEXT_DATA.search(html)
    if m is None:
        raise PageIllisibleError("donnees de page absentes")
    try:
        return json.loads(m.group(1))["props"]["pageProps"]
    except (ValueError, KeyError, TypeError) as exc:
        raise PageIllisibleError(f"donnees de page invalides : {exc}") from exc


def _date(brut: str) -> datetime:
    d = datetime.fromisoformat(brut.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def lire_calendrier(html: str) -> list[MatchCalendrier]:
    """Tous les matchs de la saison d'un championnat, hors matchs annules."""
    props = _page_props(html)
    bruts = (props.get("fixtures") or {}).get("allMatches")
    if bruts is None:
        raise PageIllisibleError("calendrier absent")
    out = []
    for m in bruts:
        statut = m.get("status") or {}
        if statut.get("cancelled") or not statut.get("utcTime") or not m.get("pageUrl"):
            continue
        out.append(MatchCalendrier(
            match_id=int(m["id"]),
            page_url=m["pageUrl"].split("#")[0],
            kickoff=_date(statut["utcTime"]),
            home=m["home"]["name"],
            away=m["away"]["name"],
            termine=bool(statut.get("finished")),
        ))
    return out


def _equipe(brut: dict[str, Any] | None) -> CompoEquipe | None:
    brut = brut or {}
    joueurs = []
    for j in brut.get("starters") or []:
        place = j.get("horizontalLayout") or {}
        if not j.get("id") or not j.get("name"):
            return None
        maillot = str(j.get("shirtNumber") or "")
        joueurs.append({
            "fotmob_id": int(j["id"]),
            "name": j["name"],
            "shirt": int(maillot) if maillot.isdigit() else None,
            "position_id": j.get("positionId"),
            "x": place.get("x"),
            "y": place.get("y"),
        })
    if len(joueurs) != 11:
        return None
    return CompoEquipe(brut.get("name") or "", brut.get("formation"), joueurs)


def lire_compo(html: str) -> CompoPage:
    """Compo portee par une page de match."""
    props = _page_props(html)
    match_id = (props.get("general") or {}).get("matchId")
    if not match_id:
        raise PageIllisibleError("numero de match absent")
    lineup = (props.get("content") or {}).get("lineup") or {}
    nature = {"predicted": TYPE_PROBABLE, "standard": TYPE_OFFICIELLE}.get(
        lineup.get("lineupType") or "")
    home, away = _equipe(lineup.get("homeTeam")), _equipe(lineup.get("awayTeam"))
    if nature is None or (home is None and away is None):
        return CompoPage(int(match_id), None)
    return CompoPage(int(match_id), nature, home, away)
