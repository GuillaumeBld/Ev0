"""Bascule de compo dans le calculateur : l'API joint les autres compos du match
(officielle, probable Bzzoiro, ta compo enregistrée), hors compo retenue."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.api.lineups as lineups_api

_ORDRE = {"official": 0, "bzzoiro": 1, "probable_manual": 2}


def _session(lineups, players_by_id):
    """execute #1 = les compos candidates, puis les joueurs de chaque compo."""
    results = []
    r = MagicMock()
    r.scalars.return_value.all.return_value = lineups
    results.append(r)
    for lu in sorted(lineups, key=lambda x: _ORDRE[x.lineup_type]):
        rp = MagicMock()
        rp.scalars.return_value.all.return_value = players_by_id[lu.id]
        results.append(rp)
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=results)
    return session


def _joueurs(ids):
    return [SimpleNamespace(player_name=f"J{i}", position="MID", is_starter=True,
                            jersey_number=None, player_api_id=i) for i in ids]


async def _hydrate(players, session):  # noqa: ARG001
    return []


def _ids_par_compo(mapping):
    async def f(lineup_id, session):  # noqa: ARG001
        return mapping.get(lineup_id)
    return f


@pytest.mark.asyncio
async def test_officielle_retenue_propose_probable_bzzoiro_et_ta_compo():
    manual = SimpleNamespace(id=2, lineup_type="probable_manual")
    bzz = SimpleNamespace(id=3, lineup_type="bzzoiro")
    session = _session([manual, bzz], {2: _joueurs(range(1, 11)), 3: _joueurs(range(5, 15))})
    with patch.object(lineups_api, "_starter_ids_for_lineup",
                      _ids_par_compo({2: list(range(1, 11)), 3: list(range(5, 15))})), \
         patch.object(lineups_api, "_hydrate_strikers", _hydrate):
        alts = await lineups_api._alternative_lineups(7, "X", "official", session)
    # Ordre : probable Bzzoiro, puis la tienne.
    assert [a.lineup_type for a in alts] == ["bzzoiro", "probable_manual"]
    assert alts[1].starter_ids == list(range(1, 11))


@pytest.mark.asyncio
async def test_ta_compo_retenue_propose_la_probable_bzzoiro():
    bzz = SimpleNamespace(id=3, lineup_type="bzzoiro")
    session = _session([bzz], {3: _joueurs(range(20, 30))})
    with patch.object(lineups_api, "_starter_ids_for_lineup", _ids_par_compo({3: list(range(20, 30))})), \
         patch.object(lineups_api, "_hydrate_strikers", _hydrate):
        alts = await lineups_api._alternative_lineups(7, "X", "probable_manual", session)
    assert [a.lineup_type for a in alts] == ["bzzoiro"]


@pytest.mark.asyncio
async def test_ta_compo_sans_identifiants_n_est_pas_proposee():
    manual = SimpleNamespace(id=2, lineup_type="probable_manual")
    joueurs = [SimpleNamespace(player_name="J", position="MID", is_starter=True,
                               jersey_number=None, player_api_id=None)] * 10
    session = _session([manual], {2: joueurs})
    with patch.object(lineups_api, "_starter_ids_for_lineup", AsyncMock(return_value=None)):
        assert await lineups_api._alternative_lineups(7, "X", "official", session) == []


@pytest.mark.asyncio
async def test_compo_sans_titulaires_identifies_n_est_pas_proposee():
    bzz = SimpleNamespace(id=3, lineup_type="bzzoiro")
    session = _session([bzz], {3: _joueurs(range(1, 11))})
    with patch.object(lineups_api, "_starter_ids_for_lineup", AsyncMock(return_value=[])):
        assert await lineups_api._alternative_lineups(7, "X", "official", session) == []
