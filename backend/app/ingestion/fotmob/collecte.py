"""Collecte des dispositions FotMob : probables, officielles, matchs passes.

A chaque passage (10 min) :
1. calendrier de chaque championnat suivi, deux fois par jour au plus, pour
   relier les matchs Ev0 a leur page ;
2. pages des matchs proches, d'autant plus souvent que le coup d'envoi approche ;
3. quelques matchs deja joues dont la page montre encore la compo.

Une page a la fois, espacees. Au premier refus (403, 429...), tout s'arrete
pour six heures : on n'insiste pas et on ne contourne rien.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.fotmob.liaison import (
    ClubEv0,
    JoueurEv0,
    MatchEv0,
    relier_joueurs,
    relier_matchs,
)
from app.ingestion.fotmob.pages import (
    BASE,
    TYPE_OFFICIELLE,
    CompoEquipe,
    PageIllisibleError,
    lire_calendrier,
    lire_compo,
)
from app.models.bzzoiro import BzzPlayer, BzzPlayerMatchStat, BzzTeam
from app.models.canonical_teams import CanonicalTeam
from app.models.fixtures import Fixture
from app.models.fotmob import (
    ETAT_PERDU,
    ETAT_SUIVI,
    ETAT_TERMINE,
    FotmobLineup,
    FotmobMatch,
    FotmobPlayer,
)
from app.services.atlas_source import club_squad_filter

logger = logging.getLogger(__name__)

# Championnats suivis : id interne Bzzoiro -> page FotMob. Adresses verifiees
# le 30/12/2026.
CHAMPIONNATS: dict[int, str] = {
    1: "/leagues/47/matches/premier-league",
    3: "/leagues/87/matches/laliga",
    4: "/leagues/55/matches/serie",
    5: "/leagues/54/matches/bundesliga",
    6: "/leagues/53/matches/ligue-1",
    7: "/leagues/42/matches/champions-league",
    2: "/leagues/61/matches/liga-portugal",
    10: "/leagues/57/matches/eredivisie",
    11: "/leagues/71/matches/super-lig",
    12: "/leagues/48/matches/championship",
    13: "/leagues/64/matches/premiership",
    14: "/leagues/40/matches/first-division",
    89: "/leagues/110/matches/ligue-2",
}

PAUSE_PAGES = 1.5
PAUSE_REFUS = timedelta(hours=6)
PAS_CALENDRIER = timedelta(hours=12)
HORIZON = timedelta(hours=48)
FIN_DE_SUIVI = timedelta(hours=3)
MAX_PAGES_PROCHES = 60
MAX_PAGES_PASSEES = 5
# Une compo dont trop peu de joueurs sont reconnus vient sans doute d'un match
# mal relie : elle n'est pas gardee.
MIN_JOUEURS_RELIES = 7
MAX_ECHECS_DE_SUITE = 3

# Memoire du worker : un redemarrage coute au pire une lecture de plus.
_calendrier_lu: dict[int, datetime] = {}
_pause_jusqua: datetime | None = None


class RefusFotmobError(Exception):
    """FotMob refuse de repondre : on arrete."""


@dataclass
class Bilan:
    relies: int = 0
    pages: int = 0
    compos: int = 0
    perdus: int = 0
    echecs: int = 0
    arrete: bool = False


def _utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def lecture_due(kickoff: datetime, lu: datetime | None, now: datetime) -> bool:
    """Faut-il relire la page d'un match proche ?"""
    reste = kickoff - now
    if reste > HORIZON or reste < -FIN_DE_SUIVI:
        return False
    if lu is None:
        return True
    if reste > timedelta(hours=6):
        pas = timedelta(hours=6)
    elif reste > timedelta(minutes=90):
        pas = timedelta(hours=1)
    elif reste > timedelta(0):
        pas = timedelta(minutes=9)  # chaque passage du job
    else:
        # Une lecture apres le coup d'envoi, puis toutes les 30 min.
        return lu < kickoff or now - lu >= timedelta(minutes=30)
    return now - lu >= pas


async def _page(client: httpx.AsyncClient, chemin: str) -> str:
    r = await client.get(BASE + chemin)
    if r.status_code in (401, 403, 429, 503) or "TURNSTILE" in r.text[:200]:
        raise RefusFotmobError(f"HTTP {r.status_code} sur {chemin}")
    if r.status_code != 200:
        raise PageIllisibleError(f"HTTP {r.status_code} sur {chemin}")
    return r.text


async def relier_calendrier(
    session: AsyncSession, competition_api_id: int, html: str,
) -> int:
    """Relie a leur page les matchs Ev0 du championnat pas encore relies."""
    calendrier = lire_calendrier(html)
    if not calendrier:
        return 0
    deja = select(FotmobMatch.fixture_id)
    fixtures = (await session.execute(
        select(Fixture).where(
            Fixture.competition_api_id == competition_api_id,
            Fixture.kickoff_utc >= min(m.kickoff for m in calendrier) - timedelta(days=1),
            Fixture.id.not_in(deja),
        )
    )).scalars().all()
    if not fixtures:
        return 0

    team_ids = {i for f in fixtures for i in (f.home_bzz_team_id, f.away_bzz_team_id) if i}
    noms: dict[int, list[str]] = {}
    for tid, nom in (await session.execute(
        select(BzzTeam.api_id, BzzTeam.name).where(BzzTeam.api_id.in_(team_ids))
    )).all():
        noms.setdefault(tid, []).append(nom)
    for tid, fr, en, alias in (await session.execute(
        select(CanonicalTeam.bzz_team_id, CanonicalTeam.name_fr, CanonicalTeam.name_en,
               CanonicalTeam.aliases).where(CanonicalTeam.bzz_team_id.in_(team_ids))
    )).all():
        noms.setdefault(tid, []).extend(n for n in (fr, en, *(alias or [])) if n)

    def club(nom: str, tid: int | None) -> ClubEv0:
        return ClubEv0((nom, *noms.get(tid or 0, [])))

    liens = relier_matchs(
        [MatchEv0(f.id, _utc(f.kickoff_utc), club(f.home_team, f.home_bzz_team_id),
                  club(f.away_team, f.away_bzz_team_id)) for f in fixtures],
        calendrier,
    )
    pris = set((await session.execute(
        select(FotmobMatch.match_id).where(
            FotmobMatch.match_id.in_([m.match_id for m in liens.values()]))
    )).scalars().all())
    n = 0
    for fixture_id, m in liens.items():
        if m.match_id in pris:
            continue
        session.add(FotmobMatch(
            fixture_id=fixture_id, match_id=m.match_id, page_url=m.page_url, etat=ETAT_SUIVI))
        n += 1
    await session.commit()
    return n


async def _effectif(
    session: AsyncSession, fixture: Fixture, is_home: bool,
) -> list[JoueurEv0]:
    """Effectif actuel du club, plus ceux qui ont joue CE match pour lui
    (un joueur transfere depuis n'est plus dans l'effectif)."""
    team_id = fixture.home_bzz_team_id if is_home else fixture.away_bzz_team_id
    filtres = []
    if team_id is not None:
        filtres.append(club_squad_filter(team_id))
    event = (fixture.external_id or "").removeprefix("bzz_")
    if event.isdigit():
        filtres.append(BzzPlayer.api_id.in_(
            select(BzzPlayerMatchStat.player_api_id).where(
                BzzPlayerMatchStat.event_api_id == int(event),
                BzzPlayerMatchStat.is_home.is_(is_home),
            )
        ))
    if not filtres:
        return []
    rows = (await session.execute(
        select(BzzPlayer.api_id, BzzPlayer.name, BzzPlayer.jersey_number).where(or_(*filtres))
    )).all()
    return [JoueurEv0(*r) for r in rows]


def _signature(formation: str | None, joueurs: list[dict[str, Any]]) -> tuple:
    return formation, tuple(sorted(
        (j["fotmob_id"], j["position_id"] or 0) for j in joueurs))


async def enregistrer_compo(
    session: AsyncSession, fixture: Fixture, is_home: bool, nature: str,
    compo: CompoEquipe, now: datetime,
) -> bool:
    """Garde la compo si elle est fiable. Vrai si elle est enregistree ou
    confirmee, faux si trop peu de joueurs sont reconnus."""
    ids = [j["fotmob_id"] for j in compo.joueurs]
    connus = dict((await session.execute(
        select(FotmobPlayer.fotmob_id, FotmobPlayer.player_api_id)
        .where(FotmobPlayer.fotmob_id.in_(ids))
    )).tuples().all())
    joueurs = relier_joueurs(
        compo.joueurs, await _effectif(session, fixture, is_home), connus)
    relies = [j for j in joueurs if j["player_api_id"] is not None]
    if len(relies) < MIN_JOUEURS_RELIES:
        logger.warning(
            "FotMob : compo ecartee, %d joueurs reconnus sur 11 (match %s, %s contre %s)",
            len(relies), fixture.id, compo.nom,
            fixture.home_team if is_home else fixture.away_team,
        )
        return False
    for j in relies:
        if j["fotmob_id"] not in connus:
            session.add(FotmobPlayer(
                fotmob_id=j["fotmob_id"], player_api_id=j["player_api_id"], name=j["name"]))

    derniere = (await session.execute(
        select(FotmobLineup).where(
            FotmobLineup.fixture_id == fixture.id,
            FotmobLineup.is_home.is_(is_home),
            FotmobLineup.lineup_type == nature,
        ).order_by(FotmobLineup.id.desc()).limit(1)
    )).scalar_one_or_none()
    if derniere is not None and _signature(derniere.formation, derniere.players) == _signature(
        compo.formation, joueurs
    ):
        derniere.last_seen_utc = now
        # Un joueur relie depuis la derniere lecture complete la ligne.
        derniere.players = joueurs
    else:
        session.add(FotmobLineup(
            fixture_id=fixture.id, is_home=is_home, lineup_type=nature,
            formation=compo.formation, players=joueurs,
            first_seen_utc=now, last_seen_utc=now,
        ))
    return True


async def lire_match(
    session: AsyncSession, client: httpx.AsyncClient, lien: FotmobMatch,
    fixture: Fixture, now: datetime, bilan: Bilan,
) -> None:
    """Lit la page d'un match et met a jour ses compos et son etat."""
    page = lire_compo(await _page(client, lien.page_url))
    lien.lu_utc = now
    commence = _utc(fixture.kickoff_utc) <= now
    if page.match_id != lien.match_id:
        # Avant le match, la page peut encore montrer l'affiche precedente.
        if commence:
            lien.etat = ETAT_PERDU
            bilan.perdus += 1
        return
    gardees = 0
    for is_home, compo in ((True, page.home), (False, page.away)):
        if page.type and compo is not None and await enregistrer_compo(
            session, fixture, is_home, page.type, compo, now
        ):
            gardees += 1
    bilan.compos += gardees
    fini = now - _utc(fixture.kickoff_utc) > FIN_DE_SUIVI
    # Match passe : une seule lecture, quel que soit le resultat.
    if fini or (commence and page.type == TYPE_OFFICIELLE and gardees == 2):
        lien.etat = ETAT_TERMINE


async def _a_lire(session: AsyncSession, now: datetime) -> list[tuple[FotmobMatch, Fixture]]:
    base = (
        select(FotmobMatch, Fixture).join(Fixture, Fixture.id == FotmobMatch.fixture_id)
        .where(FotmobMatch.etat == ETAT_SUIVI)
    )
    proches = (await session.execute(
        base.where(
            Fixture.kickoff_utc <= now + HORIZON,
            Fixture.kickoff_utc >= now - FIN_DE_SUIVI,
            Fixture.status != "postponed",
        ).order_by(Fixture.kickoff_utc)
    )).tuples().all()
    dus = [
        (m, f) for m, f in proches
        if lecture_due(_utc(f.kickoff_utc), _utc(m.lu_utc) if m.lu_utc else None, now)
    ][:MAX_PAGES_PROCHES]
    passes = (await session.execute(
        base.where(
            Fixture.kickoff_utc < now - FIN_DE_SUIVI, Fixture.status == "finished",
            # Une page en echec attend un jour, sans bloquer les autres.
            or_(FotmobMatch.lu_utc.is_(None), FotmobMatch.lu_utc < Fixture.kickoff_utc,
                FotmobMatch.lu_utc < now - timedelta(days=1)),
        ).order_by(Fixture.kickoff_utc.desc()).limit(MAX_PAGES_PASSEES)
    )).tuples().all()
    return [*dus, *passes]


async def collecter(
    session: AsyncSession, client: httpx.AsyncClient, now: datetime | None = None,
    pause: float = PAUSE_PAGES,
) -> Bilan:
    """Un passage complet. Ne leve pas pour un refus ou une page illisible."""
    global _pause_jusqua
    now = now or datetime.now(UTC)
    bilan = Bilan()
    if _pause_jusqua is not None and now < _pause_jusqua:
        bilan.arrete = True
        return bilan

    echecs_de_suite = 0

    async def essayer(action, libelle: str, en_echec) -> bool:
        """Vrai si l'on peut continuer. `en_echec` note l'essai rate, pour que
        la meme page ne soit pas redemandee a chaque passage."""
        nonlocal echecs_de_suite
        global _pause_jusqua
        bilan.pages += 1
        try:
            await action()
            echecs_de_suite = 0
        except RefusFotmobError as exc:
            await session.rollback()
            _pause_jusqua = now + PAUSE_REFUS
            bilan.echecs += 1
            bilan.arrete = True
            logger.error("FotMob refuse l'acces (%s) : collecte en pause 6 h", exc)
            return False
        except (PageIllisibleError, httpx.HTTPError) as exc:
            await session.rollback()
            bilan.echecs += 1
            echecs_de_suite += 1
            logger.warning("FotMob : echec sur %s : %r", libelle, exc)
            await en_echec()
            if echecs_de_suite >= MAX_ECHECS_DE_SUITE:
                bilan.arrete = True
                logger.error("FotMob : %d echecs de suite, passage arrete", echecs_de_suite)
                return False
        await asyncio.sleep(pause)
        return True

    for cid, chemin in CHAMPIONNATS.items():
        lu = _calendrier_lu.get(cid)
        if lu is not None and now - lu < PAS_CALENDRIER:
            continue

        async def calendrier(cid=cid, chemin=chemin) -> None:
            bilan.relies += await relier_calendrier(session, cid, await _page(client, chemin))
            _calendrier_lu[cid] = now

        async def calendrier_en_echec(cid=cid) -> None:
            _calendrier_lu[cid] = now - PAS_CALENDRIER + timedelta(hours=1)

        if not await essayer(calendrier, chemin, calendrier_en_echec):
            return bilan

    # Identifiants, pas objets : un rollback perime les objets de la session.
    ids = [m.fixture_id for m, _ in await _a_lire(session, now)]
    for fixture_id in ids:
        async def match(fixture_id=fixture_id) -> None:
            lien = await session.get(FotmobMatch, fixture_id)
            fixture = await session.get(Fixture, fixture_id)
            if lien is None or fixture is None:
                return
            await lire_match(session, client, lien, fixture, now, bilan)
            await session.commit()

        async def match_en_echec(fixture_id=fixture_id) -> None:
            lien = await session.get(FotmobMatch, fixture_id)
            if lien is not None:
                lien.lu_utc = now
                await session.commit()

        if not await essayer(match, f"match {fixture_id}", match_en_echec):
            return bilan
    return bilan
