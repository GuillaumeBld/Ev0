"""Bascule sur l'API Bzzoiro v2 (la v1 rend 410 Gone depuis le 04/12/2026).

Les reponses ci-dessous reprennent des lignes reelles relevees le 04/12/2026
(Brentford - Manchester City, Arsenal - Manchester City).
"""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.ingestion.bzzoiro.sync_events import EVENTS_PATH, sync_events, valeurs_match
from app.ingestion.bzzoiro.sync_match_detail import ecrire_xg_match, xg_match

MATCH_V2 = {
    "id": 209667, "league_id": 1, "season_id": 1058,
    "home_team_id": 16, "home_team": "Brentford",
    "away_team_id": 12, "away_team": "Manchester City",
    "event_date": "2026-12-05T20:00:00+00:00", "status": "notstarted",
    "replaced_by": None, "round_number": 14, "period": "", "current_minute": None,
    "home_score": None, "away_score": None, "home_score_ht": None, "away_score_ht": None,
    "has_xg": False,
}


def test_valeurs_match_lit_les_cles_a_plat_de_la_v2():
    now = datetime.now(UTC)
    v = valeurs_match(MATCH_V2, now)
    assert v["api_id"] == 209667
    assert v["league_api_id"] == 1
    assert (v["home_team_api_id"], v["away_team_api_id"]) == (16, 12)
    assert v["event_date"] == datetime(2026, 12, 5, 20, 0, tzinfo=UTC)
    assert v["status"] == "notstarted"
    assert v["round_number"] == 14
    assert v["synced_at"] is now


def test_valeurs_match_ne_touche_jamais_aux_blocs_du_detail_de_match():
    """xG, tirs, incidents, compos et cotes viennent d'ailleurs : la synchro
    du calendrier ne doit pas les remettre a vide a chaque passage."""
    v = valeurs_match(MATCH_V2, datetime.now(UTC))
    for col in ("home_xg", "away_xg", "shotmap", "incidents", "momentum",
                "average_positions", "lineups", "odds_1x2"):
        assert col not in v


def test_valeurs_match_score_final():
    fini = {**MATCH_V2, "status": "finished", "period": "FT", "current_minute": 96,
            "home_score": 2, "away_score": 2, "home_score_ht": 1, "away_score_ht": 1}
    v = valeurs_match(fini, datetime.now(UTC))
    assert (v["status"], v["home_score"], v["away_score"]) == ("finished", 2, 2)
    assert (v["home_score_ht"], v["away_score_ht"]) == (1, 1)


def test_valeurs_match_sans_identifiant():
    assert valeurs_match({"league_id": 1}, datetime.now(UTC)) is None


async def test_sync_events_interroge_la_v2_par_league_id():
    client = MagicMock()
    client.get_all = AsyncMock(return_value=[MATCH_V2])
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[209667])))
    ))
    session.commit = AsyncMock()

    n = await sync_events(session, client, league_internal_ids=[1])

    assert n == 1
    path, = client.get_all.call_args.args
    params = client.get_all.call_args.kwargs["params"]
    assert path == EVENTS_PATH == "/api/v2/events/"
    assert params["league_id"] == 1
    assert "league" not in params  # parametre inconnu de la v2 : 400
    assert params["limit"] == 200


STATS_V2 = {
    "event_id": 209645,
    "stats": {
        "home": {"expected_goals": 1.95, "xg": {"actual": 2.0, "estimated": False}},
        "away": {"expected_goals": 1.04, "xg": {"actual": 1.1, "estimated": False}},
    },
    "shotmap": [{"x": 1}],
}


def test_xg_match_lit_le_xg_reel():
    assert xg_match(STATS_V2) == (2.0, 1.1)


@pytest.mark.parametrize("stats", [None, {}, {"stats": {}}, {"stats": {"home": {"xg": None}}}])
def test_xg_match_absent(stats):
    assert xg_match(stats) == (None, None)


def test_ecrire_xg_match_ne_remplace_pas_par_du_vide():
    ev = SimpleNamespace(home_xg=1.4, away_xg=0.7)
    ecrire_xg_match(ev, {"stats": {}})
    assert (ev.home_xg, ev.away_xg) == (1.4, 0.7)

    ecrire_xg_match(ev, STATS_V2)
    assert (ev.home_xg, ev.away_xg) == (2.0, 1.1)


async def test_annuaire_atlas_recupere_le_pays_des_clubs():
    """En v2, le club d'une fiche joueur n'a plus de pays : on le reprend de
    l'annuaire des equipes, sans quoi les clubs se rapprochent moins bien."""
    from app.ingestion.atlas_universe import build_directories, fetch_all_bzz_players

    pages = {
        "/api/v2/teams/": {"results": [{"id": 16, "name": "Brentford", "country": "England"},
                                       {"id": 466, "name": "Scotland", "country": "Scotland"}],
                           "next": None},
        "/api/v2/players/": {
            "results": [{"id": 2373, "name": "Aaron Hickey", "height_cm": 185,
                         "current_team": {"id": 16, "name": "Brentford"},
                         "national_team": {"id": 466, "name": "Scotland"},
                         "attributes_history": [{"year": 2023}]}],
            "next": "https://sports.bzzoiro.com/api/v2/players/?limit=200&offset=200",
        },
        "/api/v2/players/?limit=200&offset=200": {
            "results": [{"id": 9, "name": "Sans club", "current_team": None}], "next": None,
        },
    }
    client = MagicMock()
    client.get_page = AsyncMock(side_effect=lambda path, params=None: pages[path])

    rows = await fetch_all_bzz_players(client)

    assert [r["id"] for r in rows] == [2373, 9]
    assert rows[0]["current_team"]["country"] == "England"
    assert rows[0]["height_cm"] == 185
    assert "attributes_history" not in rows[0]  # champs inutiles ecartes
    clubs, nations = build_directories(rows)
    assert clubs[16] == ("Brentford", "England")
    assert nations[466] == ("Scotland", "Scotland")


# --- xG d'apres-match, tous championnats ------------------------------------

def _session_avec(evenements):
    session = MagicMock()
    resultat = MagicMock()
    resultat.scalars.return_value.all.return_value = evenements
    session.execute = AsyncMock(return_value=resultat)
    session.commit = AsyncMock()
    return session


def _stats(home, away):
    return {"stats": {"home": {"xg": {"actual": home}}, "away": {"xg": {"actual": away}}}}


@pytest.mark.asyncio
async def test_sync_xg_apres_match_ecrit_l_xg_de_tout_championnat():
    from app.ingestion.bzzoiro.sync_match_detail import sync_xg_apres_match

    portugal = SimpleNamespace(api_id=603205, home_xg=None, away_xg=None)
    sans_xg = SimpleNamespace(api_id=655387, home_xg=None, away_xg=None)
    en_panne = SimpleNamespace(api_id=1, home_xg=None, away_xg=None)
    session = _session_avec([portugal, sans_xg, en_panne])
    client = MagicMock()

    async def get_page(path):
        if "/603205/" in path:
            return _stats(1.0, 0.56)
        if "/655387/" in path:
            return _stats(None, None)
        raise RuntimeError("503")

    client.get_page = AsyncMock(side_effect=get_page)

    assert await sync_xg_apres_match(session, client) == (1, 1, 1)
    assert (portugal.home_xg, portugal.away_xg) == (1.0, 0.56)
    assert sans_xg.home_xg is None and en_panne.home_xg is None
    client.get_page.assert_any_await("/api/v2/events/603205/stats/")
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_sync_xg_apres_match_ne_filtre_pas_par_championnat():
    """La file couvre tous les championnats ; seule la date la borne."""
    from app.ingestion.bzzoiro.sync_match_detail import sync_xg_apres_match

    session = _session_avec([])
    await sync_xg_apres_match(session, MagicMock())
    sql = str(session.execute.await_args.args[0]).split("WHERE", 1)[1]
    assert "league_api_id" not in sql
    assert "home_xg IS NULL" in sql
    assert "event_date >=" in sql
