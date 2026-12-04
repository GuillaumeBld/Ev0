"""Tests for sync_predictions module."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.ingestion.bzzoiro.sync_predictions import sync_predictions


def _make_session(event_ids: list[int]) -> MagicMock:
    """Return a mock session whose first execute() returns the given event IDs.

    Subsequent execute() calls (the upsert statements) return a plain mock so
    that ``await session.execute(stmt)`` succeeds.
    """
    # Build a fake result for the event-ID query
    event_result = MagicMock()
    event_result.fetchall.return_value = [(eid,) for eid in event_ids]

    upsert_result = MagicMock()

    call_count = {"n": 0}

    async def execute_side_effect(stmt, *args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return event_result
        return upsert_result

    session = MagicMock()
    session.execute = AsyncMock(side_effect=execute_side_effect)
    session.commit = AsyncMock()
    return session


def _v2(event_id, prob_home, predicted, recommend):
    """Prediction au format /api/v2/predictions/ (valeurs rangees par marche)."""
    return {
        "id": event_id * 10,
        "created_at": "2026-04-09T12:00:00Z",
        "event": {"id": event_id, "event_date": "2026-04-10T19:00:00Z", "status": "notstarted"},
        "markets": {
            "match_result": {"prob_home": prob_home, "prob_draw": 25.0, "prob_away": 20.0,
                             "predicted": predicted},
            "expected_goals": {"home": 1.8, "away": 1.1},
            "over_under": {"prob_over_15": 82.0, "prob_over_25": 61.0, "prob_over_35": 35.0},
            "btts": {"prob_yes": 48.0},
            "score": {"most_likely": "2-1"},
        },
        "recommendations": {"favorite": predicted, "favorite_prob": prob_home,
                            "bet_favorite": recommend, "over_15": True, "over_25": False,
                            "over_35": False, "btts": False, "winner": recommend},
        "model": {"confidence": 0.72, "version": "dc-blend-v1"},
    }


def test_valeurs_prediction_remet_les_marches_a_plat():
    from app.ingestion.bzzoiro.sync_predictions import valeurs_prediction

    v = valeurs_prediction(_v2(1001, 55.0, "H", True))
    assert v["event_api_id"] == 1001
    assert v["prob_home_win"] == 55.0
    assert v["prob_draw"] == 25.0
    assert v["prob_away_win"] == 20.0
    assert v["predicted_result"] == "H"
    assert (v["expected_home_goals"], v["expected_away_goals"]) == (1.8, 1.1)
    assert (v["prob_over_15"], v["prob_over_25"], v["prob_over_35"]) == (82.0, 61.0, 35.0)
    assert v["prob_btts_yes"] == 48.0
    assert v["most_likely_score"] == "2-1"
    assert (v["confidence"], v["model_version"]) == (0.72, "dc-blend-v1")
    assert v["favorite_recommend"] is True
    assert v["winner_recommend"] is True
    assert v["over_15_recommend"] is True
    assert v["created_at_bzz"].year == 2026


def test_valeurs_prediction_sans_match():
    from app.ingestion.bzzoiro.sync_predictions import valeurs_prediction

    assert valeurs_prediction({"markets": {}}) is None


def _appel_v2(client):
    path = client.get_all.call_args.args[0]
    params = client.get_all.call_args.kwargs["params"]
    assert path == "/api/v2/predictions/"
    assert set(params) == {"date_from", "date_to", "limit"}


@pytest.mark.asyncio
async def test_sync_predictions_empty():
    client = MagicMock()
    client.get_all = AsyncMock(return_value=[])

    # No upcoming events in DB — but no prediction rows either
    session = _make_session([])

    count = await sync_predictions(session, client)
    assert count == 0
    _appel_v2(client)
    # Only the event-ID query should have been executed (no upsert rows)
    assert session.execute.call_count == 1
    session.commit.assert_called_once()


@pytest.mark.asyncio
async def test_sync_predictions_basic():
    client = MagicMock()
    client.get_all = AsyncMock(return_value=[
        _v2(1001, 55.0, "H", True), _v2(1002, 30.0, "A", False), _v2(1003, 40.0, "D", False),
    ])

    # 1001 et 1002 dans la fenetre ; 1003 hors fenetre, ignore
    session = _make_session([1001, 1002])

    count = await sync_predictions(session, client)
    assert count == 2
    _appel_v2(client)
    # 1 event-ID query + 2 upserts
    assert session.execute.call_count == 3
    session.commit.assert_called_once()
