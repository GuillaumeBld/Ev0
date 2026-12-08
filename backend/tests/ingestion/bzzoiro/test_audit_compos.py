"""Controle d'apres match des compos officielles (titulaire annonce, zero minute)."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ingestion.bzzoiro import audit_compos
from app.ingestion.bzzoiro.audit_compos import (
    EcartCompo,
    auditer_compos_officielles,
    ecarts_compos_officielles,
    message_ecarts,
)


def _res(rows):
    r = MagicMock()
    r.all.return_value = rows
    return r


def _session(matchs, compos, stats):
    s = MagicMock()
    s.execute = AsyncMock(side_effect=[_res(matchs), _res(compos), _res(stats)])
    return s


def _stats(home_ids, away_ids):
    return [(p, True) for p in home_ids] + [(p, False) for p in away_ids]


@pytest.mark.asyncio
async def test_titulaire_annonce_qui_n_a_pas_joue_est_signale():
    """Schalke-Dortmund du 06/12 : Anton annonce, n'a pas joue."""
    matchs = [(900, 7, "Schalke", "Dortmund")]
    compos = [("Dortmund", 1, "Gregor Kobel"), ("Dortmund", 2, "Waldemar Anton"),
              ("Schalke", 50, "Loris Karius")]
    stats = _stats(range(50, 64), [1] + list(range(3, 16)))
    ecarts = await ecarts_compos_officielles(_session(matchs, compos, stats))
    assert ecarts == [EcartCompo(7, "Schalke - Dortmund", "Dortmund", ["Waldemar Anton"])]


@pytest.mark.asyncio
async def test_feuille_de_stats_trop_maigre_on_ne_juge_pas():
    matchs = [(900, 7, "A", "B")]
    compos = [("A", 1, "X")]
    stats = _stats(range(100, 105), [])  # 5 joueurs seulement
    assert await ecarts_compos_officielles(_session(matchs, compos, stats)) == []


@pytest.mark.asyncio
async def test_match_sans_officielle_ignore():
    s = MagicMock()
    s.execute = AsyncMock(side_effect=[_res([(900, 7, "A", "B")]), _res([])])
    assert await ecarts_compos_officielles(s) == []


def test_message_lisible():
    msg = message_ecarts([EcartCompo(7, "Schalke - Dortmund", "Dortmund", ["Waldemar Anton"])])
    assert "Schalke - Dortmund" in msg and "Waldemar Anton" in msg


@pytest.mark.asyncio
async def test_alerte_une_seule_fois_par_equipe():
    ecart = EcartCompo(7, "A - B", "B", ["X"])
    memoire: dict = {}

    async def get(k):
        return memoire.get(k)

    async def set_(k, v, ttl_seconds=0):
        memoire[k] = v

    envoi = AsyncMock(return_value=True)
    with patch.object(audit_compos, "ecarts_compos_officielles", AsyncMock(return_value=[ecart])), \
         patch("app.cache.cache_get", get), patch("app.cache.cache_set", set_), \
         patch("app.alerts.send_alert", envoi):
        assert await auditer_compos_officielles(MagicMock()) == 1
        assert await auditer_compos_officielles(MagicMock()) == 0
    envoi.assert_awaited_once()
    assert envoi.await_args.args[1] == "incidents"
