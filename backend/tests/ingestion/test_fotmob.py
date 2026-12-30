"""Collecte FotMob : lecture des pages, liaisons, suivi d'un match."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from app.ingestion.fotmob import collecte
from app.ingestion.fotmob.liaison import (
    ClubEv0,
    JoueurEv0,
    MatchEv0,
    relier_joueurs,
    relier_matchs,
)
from app.ingestion.fotmob.pages import (
    MatchCalendrier,
    PageIllisibleError,
    lire_calendrier,
    lire_compo,
)
from app.models.bzzoiro import BzzPlayer, BzzPlayerMatchStat, BzzTeam
from app.models.canonical_teams import CanonicalTeam
from app.models.fixtures import Fixture
from app.models.fotmob import FotmobLineup, FotmobMatch, FotmobPlayer

KO = datetime(2030, 3, 2, 15, 0, tzinfo=UTC)


@compiles(ARRAY, "sqlite")
@compiles(JSONB, "sqlite")
def _json_sqlite(element, compiler, **kw):  # noqa: ARG001
    return "JSON"


# ── Pages de test ────────────────────────────────────────────────


def _html(props: dict) -> str:
    data = json.dumps({"props": {"pageProps": props}})
    return f'<html><script id="__NEXT_DATA__" type="application/json">{data}</script></html>'


def _onze(debut: int, prefixe: str, poste_dernier: int = 115) -> dict:
    return {
        "name": prefixe, "formation": "4-3-3",
        "starters": [
            {"id": debut + i, "name": f"{prefixe} Joueur{chr(97 + i)}", "shirtNumber": str(i + 1),
             "positionId": poste_dernier if i == 10 else 11 + i,
             "horizontalLayout": {"x": i / 10, "y": 0.5}}
            for i in range(11)
        ],
    }


def _match(match_id: int = 900, nature: str = "predicted", **kw) -> str:
    return _html({
        "general": {"matchId": match_id},
        "content": {"lineup": {
            "lineupType": nature, "homeTeam": _onze(100, "Alpha", **kw),
            "awayTeam": _onze(200, "Beta"),
        }},
    })


def _calendrier(annule: bool = False) -> str:
    return _html({"fixtures": {"allMatches": [{
        "id": "900", "pageUrl": "/matches/alpha-vs-beta/abc#900",
        "home": {"name": "Alpha"}, "away": {"name": "Beta"},
        "status": {"utcTime": "2030-03-02T15:00:00Z", "cancelled": annule, "finished": False},
    }]}})


def test_calendrier_retire_l_ancre_et_les_matchs_annules():
    [m] = lire_calendrier(_calendrier())
    assert (m.match_id, m.page_url, m.kickoff) == (900, "/matches/alpha-vs-beta/abc", KO)
    assert lire_calendrier(_calendrier(annule=True)) == []


def test_compo_donne_la_place_de_chaque_titulaire():
    page = lire_compo(_match())
    assert (page.match_id, page.type) == (900, "predicted")
    assert page.home.formation == "4-3-3"
    assert page.home.joueurs[10] == {
        "fotmob_id": 110, "name": "Alpha Joueurk", "shirt": 11,
        "position_id": 115, "x": 1.0, "y": 0.5,
    }


def test_dernier_onze_aligne_n_est_pas_une_prevision():
    assert lire_compo(_match(nature="lastStarting11")).type is None


@pytest.mark.parametrize("html", ["<html></html>", _html({})])
def test_page_sans_les_donnees_attendues_est_signalee(html):
    with pytest.raises(PageIllisibleError):
        lire_compo(html)
    with pytest.raises(PageIllisibleError):
        lire_calendrier(html)


# ── Liaisons ─────────────────────────────────────────────────────


def _cal(match_id: int, home: str, away: str, ko: datetime = KO) -> MatchCalendrier:
    return MatchCalendrier(match_id, "/m", ko, home, away, False)


def _ev0(i: int, home: str, away: str) -> MatchEv0:
    return MatchEv0(i, KO, ClubEv0((home,)), ClubEv0((away,)))


def test_un_club_reconnu_suffit_quand_le_match_est_le_seul_possible():
    cal = [_cal(1, "1. FC Köln", "Mainz 05"), _cal(2, "Bayern München", "Freiburg")]
    assert relier_matchs([_ev0(7, "Cologne", "Mainz")], cal)[7].match_id == 1


def test_mot_trop_courant_ou_egalite_ne_relie_rien():
    cal = [_cal(1, "Manchester United", "Everton"), _cal(2, "Leeds United", "Fulham")]
    assert relier_matchs([_ev0(7, "West United", "Autre")], cal) == {}
    cal = [_cal(1, "Lens", "Nice"), _cal(2, "Brest", "Auxerre")]
    assert relier_matchs([_ev0(7, "Lens", "Auxerre")], cal) == {}


def test_match_retour_hors_fenetre_ignore():
    assert relier_matchs(
        [_ev0(7, "Lens", "Nice")], [_cal(1, "Lens", "Nice", KO + timedelta(days=90))]) == {}


def _j(fid: int, name: str, shirt: int | None = None) -> dict:
    return {"fotmob_id": fid, "name": name, "shirt": shirt}


def test_joueurs_nom_puis_maillot_jamais_de_devinette():
    effectif = [
        JoueurEv0(1, "Tino Livramento", 21), JoueurEv0(2, "Luis García", 9),
        JoueurEv0(3, "Lucas García", 14), JoueurEv0(4, "Rayan Cherki", 10),
    ]
    out = relier_joueurs([
        _j(10, "Valentino Livramento", 21),  # prenom different, meme maillot
        _j(11, "L. García"),                 # deux candidats
        _j(12, "Rayan Cherki", 47),
        _j(13, "Inconnu", 10),               # maillot seul : insuffisant
    ], effectif)
    assert [j["player_api_id"] for j in out] == [1, None, 4, None]


def test_deux_joueurs_relies_a_la_meme_personne_perdent_leur_lien():
    out = relier_joueurs(
        [_j(10, "Rayan Cherki"), _j(11, "Autre")], [JoueurEv0(4, "Rayan Cherki")], {11: 4})
    assert [j["player_api_id"] for j in out] == [None, None]


# ── Rythme de lecture ────────────────────────────────────────────


@pytest.mark.parametrize(("avant", "depuis", "due"), [
    (timedelta(hours=60), None, False),
    (timedelta(hours=40), None, True),
    (timedelta(hours=40), timedelta(hours=5), False),
    (timedelta(hours=4), timedelta(minutes=50), False),
    (timedelta(hours=4), timedelta(minutes=61), True),
    (timedelta(minutes=50), timedelta(minutes=10), True),
    (timedelta(minutes=-5), timedelta(minutes=10), True),   # lu avant le coup d'envoi
    (timedelta(minutes=-20), timedelta(minutes=10), False),  # deja relu apres
    (timedelta(hours=-4), None, False),
])
def test_lecture_due(avant, depuis, due):
    now = KO - avant
    assert collecte.lecture_due(KO, now - depuis if depuis else None, now) is due


# ── Passage complet, sur une vraie base SQLite ───────────────────


@pytest.fixture
async def session(monkeypatch):
    monkeypatch.setattr(collecte, "CHAMPIONNATS", {1: "/leagues/47/matches/x"})
    monkeypatch.setattr(collecte, "_calendrier_lu", {})
    monkeypatch.setattr(collecte, "_pause_jusqua", None)
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    tables = [m.__table__ for m in (
        BzzTeam, BzzPlayer, BzzPlayerMatchStat, CanonicalTeam, Fixture,
        FotmobMatch, FotmobLineup, FotmobPlayer)]
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Fixture.metadata.create_all(c, tables=tables))
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        s.add(Fixture(
            id=5, external_id="bzz_77", league="premier_league", season="2029-2030",
            home_team="Alpha", away_team="Beta", home_bzz_team_id=1, away_bzz_team_id=2,
            competition_api_id=1, kickoff_utc=KO, status="scheduled"))
        for equipe, nom in ((1, "Alpha"), (2, "Beta")):
            for i in range(11):
                s.add(BzzPlayer(api_id=equipe * 1000 + i, name=f"{nom} Joueur{chr(97 + i)}",
                                current_team_api_id=equipe, tm_absent_streak=0))
        await s.commit()
        yield s
    await engine.dispose()


class _Site:
    """Faux FotMob : `match` est la reponse de la page du match."""

    def __init__(self, match: str | int):
        self.match = match
        self.lues: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.lues.append(req.url.path)
        rep = _calendrier() if req.url.path.startswith("/leagues") else self.match
        return httpx.Response(rep) if isinstance(rep, int) else httpx.Response(200, text=rep)


async def _passage(session, site, now):
    async with httpx.AsyncClient(transport=httpx.MockTransport(site)) as client:
        return await collecte.collecter(session, client, now=now, pause=0)


async def _versions(session):
    return (await session.execute(
        select(FotmobLineup).where(FotmobLineup.is_home.is_(True)).order_by(FotmobLineup.id)
    )).scalars().all()


async def test_suivi_de_la_probable_a_l_officielle(session):
    site = _Site(_match())
    bilan = await _passage(session, site, KO - timedelta(hours=40))
    assert (bilan.relies, bilan.compos) == (1, 2)
    [v] = await _versions(session)
    assert [j["player_api_id"] for j in v.players] == list(range(1000, 1011))

    # Meme compo : la ligne est confirmee, pas dupliquee.
    await _passage(session, site, KO - timedelta(hours=30))
    [v] = await _versions(session)
    # SQLite rend les dates relues sans fuseau.
    assert v.last_seen_utc.replace(tzinfo=None) > v.first_seen_utc.replace(tzinfo=None)

    # Meme onze, une place change : nouvelle version.
    site.match = _match(poste_dernier=107)
    await _passage(session, site, KO - timedelta(hours=20))
    assert len(await _versions(session)) == 2

    # Officielle relue une fois apres le coup d'envoi, puis plus rien.
    site.match = _match(nature="standard")
    await _passage(session, site, KO - timedelta(minutes=50))
    assert (await session.get(FotmobMatch, 5)).etat == "suivi"
    await _passage(session, site, KO + timedelta(minutes=5))
    assert (await session.get(FotmobMatch, 5)).etat == "termine"
    assert [v.lineup_type for v in await _versions(session)] == [
        "predicted", "predicted", "official"]
    lues = len(site.lues)
    await _passage(session, site, KO + timedelta(minutes=40))
    assert len(site.lues) == lues


async def test_match_passe_dont_la_page_montre_le_retour_est_perdu(session):
    fixture = await session.get(Fixture, 5)
    fixture.status = "finished"
    await session.commit()
    bilan = await _passage(session, _Site(_match(match_id=901)), KO + timedelta(days=20))
    assert bilan.perdus == 1 and await _versions(session) == []
    assert (await session.get(FotmobMatch, 5)).etat == "perdu"


async def test_refus_met_la_collecte_en_pause(session):
    site = _Site(403)
    now = KO - timedelta(hours=40)
    assert (await _passage(session, site, now)).arrete
    lues = len(site.lues)
    assert (await _passage(session, site, now + timedelta(hours=5))).arrete
    assert len(site.lues) == lues
    site.match = _match()
    assert (await _passage(session, site, now + timedelta(hours=7))).compos == 2


async def test_page_en_echec_n_est_pas_redemandee_a_chaque_passage(session):
    site = _Site(500)
    now = KO - timedelta(hours=40)
    assert (await _passage(session, site, now)).echecs == 1
    lues = len(site.lues)
    await _passage(session, site, now + timedelta(minutes=10))
    assert len(site.lues) == lues


async def test_compo_d_inconnus_n_est_pas_gardee(session):
    for p in (await session.execute(
        select(BzzPlayer).where(BzzPlayer.api_id.in_(range(1000, 1005)))
    )).scalars():
        p.name = "Quelqu'un d'autre"
    await session.commit()
    bilan = await _passage(session, _Site(_match()), KO - timedelta(hours=40))
    assert bilan.compos == 1 and await _versions(session) == []


async def test_joueur_transfere_depuis_est_reconnu_par_sa_stat_du_match(session):
    p = (await session.execute(select(BzzPlayer).where(BzzPlayer.api_id == 1003))).scalar_one()
    p.current_team_api_id = 9
    session.add(BzzPlayerMatchStat(player_api_id=1003, event_api_id=77, is_home=True))
    await session.commit()
    await _passage(session, _Site(_match()), KO - timedelta(hours=40))
    [v] = await _versions(session)
    assert v.players[3]["player_api_id"] == 1003
