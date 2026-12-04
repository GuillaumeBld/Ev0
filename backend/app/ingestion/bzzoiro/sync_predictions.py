"""Sync bzz_predictions — predictions de match Bzzoiro (API v2).

La v1 (/api/predictions/?upcoming=true) est retiree depuis le 04/12/2026
(410 Gone). La v2 (/api/v2/predictions/) filtre par dates et range les
valeurs par marche (`markets.match_result.prob_home`, ...), aux memes echelles
(pourcentages, confiance entre 0 et 1) : `valeurs_prediction` les remet a plat
dans les colonnes existantes.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.bzzoiro.client import BzzoiroClient
from app.models.bzzoiro import BzzEvent, BzzPrediction

logger = logging.getLogger(__name__)

PREDICTIONS_PATH = "/api/v2/predictions/"


def _date(raw: str | None) -> datetime | None:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None


def valeurs_prediction(row: dict[str, Any]) -> dict[str, Any] | None:
    """Ligne bzz_predictions tiree d'une prediction v2. None sans match."""
    event_api_id = (row.get("event") or {}).get("id")
    if event_api_id is None:
        return None
    m = row.get("markets") or {}
    resultat = m.get("match_result") or {}
    buts = m.get("expected_goals") or {}
    plus_moins = m.get("over_under") or {}
    reco = row.get("recommendations") or {}
    modele = row.get("model") or {}
    return {
        "event_api_id": event_api_id,
        "created_at_bzz": _date(row.get("created_at")),
        "prob_home_win": resultat.get("prob_home"),
        "prob_draw": resultat.get("prob_draw"),
        "prob_away_win": resultat.get("prob_away"),
        "predicted_result": resultat.get("predicted"),
        "expected_home_goals": buts.get("home"),
        "expected_away_goals": buts.get("away"),
        "prob_over_15": plus_moins.get("prob_over_15"),
        "prob_over_25": plus_moins.get("prob_over_25"),
        "prob_over_35": plus_moins.get("prob_over_35"),
        "prob_btts_yes": (m.get("btts") or {}).get("prob_yes"),
        "confidence": modele.get("confidence"),
        "model_version": modele.get("version"),
        "most_likely_score": (m.get("score") or {}).get("most_likely"),
        "favorite": reco.get("favorite"),
        "favorite_prob": reco.get("favorite_prob"),
        "favorite_recommend": reco.get("bet_favorite"),
        "over_15_recommend": reco.get("over_15"),
        "over_25_recommend": reco.get("over_25"),
        "over_35_recommend": reco.get("over_35"),
        "btts_recommend": reco.get("btts"),
        "winner_recommend": reco.get("winner"),
    }


async def sync_predictions(
    session: AsyncSession,
    client: BzzoiroClient,
    days_forward: int = 48,
) -> int:
    """Fetch all predictions from Bzzoiro and upsert into bzz_predictions.

    Only predictions for events within the next ``days_forward`` hours are
    upserted.  If no upcoming events exist in the DB yet (initial sync), the
    filter is skipped so that all predictions are persisted.

    Args:
        session: SQLAlchemy async session.
        client: Authenticated BzzoiroClient.
        days_forward: Number of hours ahead to consider for the event window.

    Returns:
        Number of predictions upserted.
    """
    now = datetime.now(UTC)
    cutoff = now + timedelta(hours=days_forward)

    event_result = await session.execute(
        select(BzzEvent.api_id).where(
            BzzEvent.event_date >= now,
            BzzEvent.event_date <= cutoff,
        )
    )
    upcoming_event_ids = {row[0] for row in event_result.fetchall()}

    rows = await client.get_all(
        PREDICTIONS_PATH,
        params={
            "date_from": now.date().isoformat(),
            "date_to": cutoff.date().isoformat(),
            "limit": 200,
        },
    )
    count = 0
    for row in rows:
        values = valeurs_prediction(row)
        if values is None:
            logger.warning("Prediction row missing event id — skipping: %r", row)
            continue
        event_api_id = values["event_api_id"]

        if upcoming_event_ids and event_api_id not in upcoming_event_ids:
            continue

        stmt = pg_insert(BzzPrediction).values(**values).on_conflict_do_update(
            index_elements=["event_api_id"],
            set_={k: v for k, v in values.items() if k != "event_api_id"},
        )
        await session.execute(stmt)
        count += 1

    await session.commit()
    logger.info("Synced %d predictions", count)
    return count
