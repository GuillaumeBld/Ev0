from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from app.ingestion.bzzoiro import sync_heatmaps as sh
from app.ingestion.bzzoiro.client import BzzoiroQuotaExhausted

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
PAGE = {"event_id": 1, "count": 1, "heatmaps": [
    {"player_id": 3748, "team_id": 14, "minutes_played": 90, "points": [{"x": 13.0, "y": 24.0}]},
]}


def _session(ids):
    s = MagicMock()
    s.execute = AsyncMock(return_value=MagicMock(
        scalars=lambda: MagicMock(all=lambda: ids)))
    s.commit = AsyncMock()
    return s


def _erreur(code):
    return httpx.HTTPStatusError("x", request=httpx.Request("GET", "http://x"),
                                 response=httpx.Response(code))


@pytest.fixture
def notes(monkeypatch):
    m = AsyncMock()
    monkeypatch.setattr(sh, "_enregistrer", m)
    return m


def test_lire_garde_les_points_et_ignore_les_incomplets():
    data = {"heatmaps": PAGE["heatmaps"] + [
        {"player_id": None, "points": [{"x": 1, "y": 1}]},
        {"player_id": 5, "points": []},
        {"player_id": 6, "points": [{"x": None, "y": 3}]},
    ]}
    assert sh.lire_heatmaps(1, data) == [{
        "event_api_id": 1, "player_api_id": 3748, "team_api_id": 14,
        "minutes_played": 90, "points": [[13.0, 24.0]],
    }]
    assert sh.lire_heatmaps(1, None) == []


def test_requete_du_plus_ancien_au_plus_recent():
    sql = str(sh.requete_a_lire(NOW, 10).compile(dialect=postgresql.dialect()))
    assert "ORDER BY bzz_events.event_date, bzz_events.api_id" in sql


async def test_404_compte_comme_vide(notes):
    client = MagicMock(get_page=AsyncMock(side_effect=[PAGE, _erreur(404)]))
    assert await sh.sync_heatmaps(_session([1, 2]), client, now=NOW) == (1, 1, 0)
    assert notes.await_count == 2


async def test_echec_reseau_non_note_et_arret_apres_cinq(notes):
    client = MagicMock(get_page=AsyncMock(side_effect=_erreur(500)))
    assert await sh.sync_heatmaps(_session(list(range(9))), client, now=NOW) == (0, 0, 5)
    notes.assert_not_awaited()


async def test_quota_epuise_arrete_sans_noter(notes):
    client = MagicMock(get_page=AsyncMock(side_effect=BzzoiroQuotaExhausted("x")))
    assert await sh.sync_heatmaps(_session([1, 2]), client, now=NOW) == (0, 0, 0)
    assert client.get_page.await_count == 1
    notes.assert_not_awaited()
