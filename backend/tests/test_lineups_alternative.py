"""Bascule de compo dans le calculateur : l'API joint « l'autre » compo du match
(ta compo enregistrée quand l'officielle / la probable Bzzoiro est retenue, et
inversement)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.api.lineups as lineups_api


def _session(lineups, players_by_id):
    """execute #1 = les compos candidates, puis les joueurs de chaque compo."""
    results = []
    r = MagicMock()
    r.scalars.return_value.all.return_value = lineups
    results.append(r)
    for lu in sorted(lineups, key=lambda x: {"official": 0, "probable_manual": 1, "bzzoiro": 2}[x.lineup_type]):
        rp = MagicMock()
        rp.scalars.return_value.all.return_value = players_by_id[lu.id]
        results.append(rp)
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=results)
    return session


def _joueurs(ids):
    return [SimpleNamespace(player_name=f"J{i}", position="MID", is_starter=True,
                            jersey_number=None, player_api_id=i) for i in ids]


async def _hydrate(players, session):
    return []


@pytest.mark.asyncio
async def test_officielle_retenue_propose_ta_compo():
    manual = SimpleNamespace(id=2, lineup_type="probable_manual")
    session = _session([manual], {2: _joueurs(range(1, 11))})
    with patch.object(lineups_api, "_starter_ids_for_lineup", AsyncMock(return_value=list(range(1, 11)))), \
         patch.object(lineups_api, "_hydrate_strikers", _hydrate):
        alt = await lineups_api._alternative_lineup(7, "X", "official", session)
    assert alt is not None
    assert alt.lineup_type == "probable_manual"
    assert alt.starter_ids == list(range(1, 11))


@pytest.mark.asyncio
async def test_ta_compo_retenue_propose_la_probable_bzzoiro():
    bzz = SimpleNamespace(id=3, lineup_type="bzzoiro")
    session = _session([bzz], {3: _joueurs(range(20, 30))})
    with patch.object(lineups_api, "_starter_ids_for_lineup", AsyncMock(return_value=list(range(20, 30)))), \
         patch.object(lineups_api, "_hydrate_strikers", _hydrate):
        alt = await lineups_api._alternative_lineup(7, "X", "probable_manual", session)
    assert alt is not None
    assert alt.lineup_type == "bzzoiro"


@pytest.mark.asyncio
async def test_ta_compo_sans_identifiants_n_est_pas_proposee():
    manual = SimpleNamespace(id=2, lineup_type="probable_manual")
    joueurs = [SimpleNamespace(player_name="J", position="MID", is_starter=True,
                               jersey_number=None, player_api_id=None)] * 10
    session = _session([manual], {2: joueurs})
    with patch.object(lineups_api, "_starter_ids_for_lineup", AsyncMock(return_value=None)):
        assert await lineups_api._alternative_lineup(7, "X", "official", session) is None


@pytest.mark.asyncio
async def test_pas_de_bascule_sur_derniere_compo_connue():
    session = AsyncMock()
    assert await lineups_api._alternative_lineup(7, "X", "last_known", session) is None
    session.execute.assert_not_called()
