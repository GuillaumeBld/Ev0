"""Pannes Betclic / PMU et échecs d'enregistrement (29/12/2026).

- une lecture Betclic ou PMU en erreur est reprise 5 min plus tard, pour ce
  book seul, et sonne après 3 passages ratés ;
- un résultat impossible à enregistrer n'emporte plus tout le passage.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ingestion import betclic_grpc_scraper, pmu_scraper
from app.ingestion.odds_scheduler import OddsScheduler
from app.ingestion.scrape_result import BookReport, MatchScrapeResult
from app.models.fixtures import Fixture
from tests.ingestion.test_odds_scheduler_unibet import _fixture, _session


def _resultat(fx, book):
    return MatchScrapeResult(
        fixture_id=0, home_team=fx.home_team, away_team=fx.away_team,
        kickoff_utc=fx.kickoff_utc, league="ligue_1", bookmaker=book,
        scraped_at=datetime.now(UTC), h2h={"home": 1.5, "draw": 4.0, "away": 6.0},
    )


async def _liste_en_erreur(leagues, kickoffs, *, report):
    report.failed_leagues.update(leagues)
    return []


async def _tick(scheduler, session, *, store=None, **books):
    """Lance un passage. `books` : fonctions remplaçant chaque scraper."""
    m = {b: books.get(b) or AsyncMock(return_value=[]) for b in ("betclic", "unibet", "pmu", "ps3838")}
    store = store or AsyncMock(return_value=(0, 0))
    with (
        patch("app.ingestion.betclic_grpc_scraper.scrape_betclic_leagues", new=m["betclic"]),
        patch("app.ingestion.unibet_lvs_scraper.scrape_all_unibet", new=m["unibet"]),
        patch("app.ingestion.pmu_scraper.scrape_all_pmu", new=m["pmu"]),
        patch("app.ingestion.ps3838.scraper.scrape_ps3838", new=m["ps3838"]),
        patch("app.ingestion.odds_storage.store_match_scrape_result", new=store),
        patch("app.alerts.alert_bg") as alerte,
    ):
        n, stored = await scheduler.tick(session)
    return SimpleNamespace(n=n, stored=stored, alerte=alerte, store=store, **m)


@pytest.mark.parametrize("book, autre", [("betclic", "pmu"), ("pmu", "betclic")])
async def test_panne_reprise_cinq_minutes_plus_tard_ce_book_seul(book, autre):
    fx = _fixture(1)
    scheduler = OddsScheduler()
    await _tick(scheduler, _session([fx]), **{book: _liste_en_erreur})
    assert set(scheduler._book_retry[book]) == {1}
    assert scheduler._book_retry[autre] == {}

    etat = SimpleNamespace(fixture_id=1, last_scraped_at=datetime.now(UTC))
    t = await _tick(scheduler, _session([fx], [etat]))      # trop tôt
    getattr(t, book).assert_not_awaited()

    scheduler._book_retry[book][1] = datetime.now(UTC) - timedelta(minutes=1)
    t = await _tick(
        scheduler, _session([fx], [etat]),
        **{book: AsyncMock(return_value=[_resultat(fx, book)])},
    )
    getattr(t, book).assert_awaited_once()
    for muet in (autre, "unibet", "ps3838"):
        getattr(t, muet).assert_not_awaited()
    assert t.stored == [1]
    assert scheduler._book_retry[book] == {}


async def test_match_non_propose_pas_de_reprise():
    scheduler = OddsScheduler()
    await _tick(scheduler, _session([_fixture(1)]))
    assert scheduler._book_retry == {"betclic": {}, "pmu": {}}


async def test_scraper_qui_leve_est_repris():
    scheduler = OddsScheduler()
    await _tick(scheduler, _session([_fixture(1)]), betclic=AsyncMock(side_effect=RuntimeError("x")))
    assert set(scheduler._book_retry["betclic"]) == {1}


async def test_alerte_une_fois_apres_trois_passages_puis_de_nouveau_apres_retablissement():
    fx = _fixture(1)
    scheduler = OddsScheduler()

    async def passages(n, betclic):
        return [
            c for _ in range(n)
            for c in (await _tick(scheduler, _session([fx]), betclic=betclic)).alerte.call_args_list
        ]

    assert await passages(2, _liste_en_erreur) == []
    appels = await passages(3, _liste_en_erreur)
    assert len(appels) == 1
    assert "Betclic" in appels[0].args[0] and "ligue_1" in appels[0].args[0]
    assert appels[0].args[1] == "incidents"

    await passages(1, AsyncMock(return_value=[_resultat(fx, "betclic")]))
    scheduler._last_alert.clear()
    assert len(await passages(3, _liste_en_erreur)) == 1


def test_match_en_erreur_ne_concerne_que_son_horaire():
    ko = datetime(2030, 1, 1, 20, tzinfo=UTC)
    r = BookReport(failed_matches={("ligue_1", ko)})
    h = timedelta(hours=1)
    assert r.missed("ligue_1", ko + timedelta(minutes=30), h)
    assert not r.missed("ligue_1", ko + timedelta(hours=3), h)
    assert not r.missed("serie_a", ko, h)


async def test_betclic_signale_liste_et_match_en_erreur(monkeypatch):
    monkeypatch.setattr(betclic_grpc_scraper, "_MATCH_SLEEP", 0)
    monkeypatch.setattr(
        betclic_grpc_scraper, "_stream_first_grpc_frame",
        AsyncMock(side_effect=httpx.ConnectError("refusé")),
    )
    report = BookReport()
    assert await betclic_grpc_scraper.scrape_betclic_leagues(["ligue_1"], report=report) == []
    assert report.failed_leagues == {"ligue_1"}

    ko = datetime(2030, 1, 1, 20, tzinfo=UTC)
    monkeypatch.setattr(
        betclic_grpc_scraper, "_fetch_competition_matches_grpc",
        AsyncMock(return_value=[
            {"match_id": 1, "home_team": "A", "away_team": "B", "kickoff_utc": ko},
        ]),
    )
    report = BookReport()
    await betclic_grpc_scraper.scrape_betclic_leagues(["ligue_1"], report=report)
    assert report.failed_leagues == set()
    assert report.failed_matches == {("ligue_1", ko)}


@pytest.mark.parametrize("statut_liste, statut_match", [(500, 200), (200, 500), (200, 200)])
async def test_pmu_signale_liste_et_match_en_erreur(monkeypatch, statut_liste, statut_match):
    def repond(req):
        if "listView" in req.url.path:
            return httpx.Response(statut_liste, json={"events": [{"event": {
                "id": 1, "start": "2030-01-01T20:00:00Z",
                "path": [{"englishName": n} for n in ("Football", "USA", "MLS")],
            }}]})
        return httpx.Response(statut_match, json={"betOffers": []})

    vrai = httpx.AsyncClient
    monkeypatch.setattr(
        pmu_scraper.httpx, "AsyncClient",
        lambda **k: vrai(transport=httpx.MockTransport(repond)),
    )
    report = BookReport()
    await pmu_scraper.scrape_all_pmu(["comp_18"], report=report)
    assert report.failed_leagues == ({"comp_18"} if statut_liste == 500 else set())
    attendu = {("comp_18", datetime(2030, 1, 1, 20, tzinfo=UTC))} if statut_match == 500 else set()
    assert report.failed_matches == attendu      # 200 sans pari : pas une panne


# ── Échec d'enregistrement ───────────────────────────────────────────────────

async def test_un_enregistrement_rate_n_emporte_pas_les_autres():
    a = _fixture(1, home="Paris Saint-Germain", away="Marseille")
    b = _fixture(2, home="Lyon", away="Nice")
    session = _session([a, b])
    scheduler = OddsScheduler()

    async def store(r, *_a, **_k):
        if r.fixture_id == 1:
            raise ValueError("ligne refusée")
        return (1, 0)

    t = await _tick(
        scheduler, session, store=AsyncMock(side_effect=store),
        betclic=AsyncMock(return_value=[_resultat(a, "betclic"), _resultat(b, "betclic")]),
    )
    assert t.stored == [2]                      # le second match est passé
    assert t.n == 2                             # le passage va au bout
    session.rollback.assert_awaited_once()
    session.commit.assert_awaited()             # les deux sont marqués lus
    assert set(scheduler._book_retry["betclic"]) == {1}
    assert "betclic (1)" in t.alerte.call_args.args[0]


async def test_apres_rollback_les_matchs_restent_lisibles():
    """Vraie session asynchrone : sans relecture, le premier attribut lu après
    le rollback lèverait MissingGreenlet et tuerait quand même le passage."""
    pytest.importorskip("aiosqlite")
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as c:
        await c.run_sync(Fixture.__table__.create)
    ko = datetime.now(UTC) + timedelta(hours=30)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        session.add_all([
            Fixture(id=i, external_id=f"t{i}", season="2026-27", league="ligue_1",
                    home_team=h, away_team=e, kickoff_utc=ko, status="scheduled")
            for i, h, e in [(1, "Paris Saint-Germain", "Marseille"), (2, "Lyon", "Nice")]
        ])
        await session.commit()
        fixtures = (await session.execute(select(Fixture))).scalars().all()
        assert len(fixtures) == 2
        await session.rollback()
        with pytest.raises(Exception, match="greenlet"):
            _ = fixtures[0].kickoff_utc
        (await session.execute(select(Fixture).where(Fixture.id.in_([1, 2])))).scalars().all()
        assert fixtures[0].home_team == "Paris Saint-Germain"
        assert fixtures[1].kickoff_utc is not None
    await engine.dispose()


# ── Joueurs d'une autre affiche du même club ─────────────────────────────────

@pytest.mark.parametrize("book", ["betclic", "pmu", "unibet"])
@pytest.mark.parametrize("decalage", [timedelta(days=-5), None])
async def test_l_autre_match_du_meme_club_n_est_jamais_colle(book, decalage):
    """Cas réel (novembre 2026) : Tottenham – Fulham portait les joueurs de
    Bournemouth, adversaire de Fulham un autre jour."""
    fx = _fixture(1, home="Tottenham", away="Fulham")
    autre = _resultat(fx, book)
    autre.home_team, autre.away_team = "Fulham", "Bournemouth"
    autre.kickoff_utc = None if decalage is None else fx.kickoff_utc + decalage
    t = await _tick(OddsScheduler(), _session([fx]), **{book: AsyncMock(return_value=[autre])})
    assert t.stored == []

    # Le bon match, lui, passe toujours, même sans horaire.
    bon = _resultat(fx, book)
    bon.kickoff_utc = autre.kickoff_utc and fx.kickoff_utc
    t = await _tick(OddsScheduler(), _session([fx]), **{book: AsyncMock(return_value=[bon])})
    assert t.stored == [1]
