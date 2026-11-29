"""Tableau des compos : une ligne par match, la compo retenue par equipe
suit la priorite du calcul (officielle > la tienne > probable Bzzoiro)."""
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

from app.api.lineups import get_lineups_status

T = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)


async def test_officielle_prime_et_compo_sans_identifiants_ignoree():
    rows = [
        # fixture, home, away, team, type, published, created, updated, titulaires, avec_id
        (1, "A", "B", "A", "bzzoiro", None, T, T, 11, 11),
        (1, "A", "B", "A", "official", T, T, T, 11, 11),
        (1, "A", "B", "B", "probable_manual", None, T, T, 10, 0),   # sans ids : ignoree
        (1, "A", "B", "B", "bzzoiro", None, T, T, 11, 11),
        (2, "C", "D", "C", "probable_manual", None, T, T, 10, 10),
        (2, "C", "D", "C", "bzzoiro", None, T, T, 11, 11),
    ]
    res = MagicMock()
    res.all.return_value = rows
    session = AsyncMock()
    session.execute = AsyncMock(return_value=res)

    out = {o.fixture_id: o for o in await get_lineups_status(72, session)}

    assert out[1].home.lineup_type == "official"
    assert out[1].home.published_at == T.isoformat()
    assert out[1].away.lineup_type == "bzzoiro"
    assert out[2].home.lineup_type == "probable_manual"
    assert out[2].away is None
