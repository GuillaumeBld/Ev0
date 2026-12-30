"""Enregistre les heatmaps Bzzoiro des matchs termines.

Mesure du 30/12/2026 : rien avant le 08/11/2026 inclus, tout a partir de la
mi-novembre. On ignore si c'est la date de lancement ou une fenetre glissante :
on lit donc du plus ancien au plus recent, pour prendre d'abord ce qui
risquerait de disparaitre.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.bzzoiro.client import BzzoiroQuotaExhausted
from app.models.bzz_heatmaps import BzzHeatmap, BzzHeatmapLecture
from app.models.bzzoiro import BzzEvent

logger = logging.getLogger(__name__)

DEBUT = datetime(2026, 11, 8, tzinfo=UTC)
# Bzzoiro publie « a few hours after full time » : coup d'envoi + 5 h.
DELAI_PUBLICATION = timedelta(hours=5)
# Un match vide est relu, puis abandonne (toutes les ligues ne sont pas couvertes).
PAUSE_RELECTURE = timedelta(hours=8)
MAX_TENTATIVES = 6
# Echecs reseau d'affilee avant d'arreter le passage.
MAX_ECHECS = 5


def lire_heatmaps(event_api_id: int, data: Any) -> list[dict[str, Any]]:
    """Lignes a enregistrer. Un joueur sans identifiant ou sans point est ignore."""
    lignes: dict[int, dict[str, Any]] = {}
    for h in (data or {}).get("heatmaps") or []:
        pid = h.get("player_id")
        points = [
            [round(float(p["x"]), 1), round(float(p["y"]), 1)]
            for p in h.get("points") or []
            if p.get("x") is not None and p.get("y") is not None
        ]
        if pid is None or not points:
            continue
        lignes[pid] = {
            "event_api_id": event_api_id,
            "player_api_id": pid,
            "team_api_id": h.get("team_id"),
            "minutes_played": h.get("minutes_played"),
            "points": points,
        }
    return list(lignes.values())


def requete_a_lire(now: datetime, limite: int):
    lec = BzzHeatmapLecture
    return (
        select(BzzEvent.api_id)
        .outerjoin(lec, lec.event_api_id == BzzEvent.api_id)
        .where(
            BzzEvent.status == "finished",
            BzzEvent.event_date >= DEBUT,
            BzzEvent.event_date <= now - DELAI_PUBLICATION,
            or_(
                lec.event_api_id.is_(None),
                and_(
                    lec.joueurs == 0,
                    lec.tentatives < MAX_TENTATIVES,
                    lec.lu_le < now - PAUSE_RELECTURE,
                ),
            ),
        )
        .order_by(BzzEvent.event_date, BzzEvent.api_id)
        .limit(limite)
    )


async def _enregistrer(
    session: AsyncSession, event_api_id: int, lignes: list[dict[str, Any]], now: datetime
) -> None:
    if lignes:
        ins = insert(BzzHeatmap).values(lignes)
        await session.execute(ins.on_conflict_do_update(
            index_elements=["event_api_id", "player_api_id"],
            set_={c: ins.excluded[c] for c in ("team_api_id", "minutes_played", "points")},
        ))
    lecture = insert(BzzHeatmapLecture).values(
        event_api_id=event_api_id, lu_le=now, joueurs=len(lignes), tentatives=1
    )
    await session.execute(lecture.on_conflict_do_update(
        index_elements=["event_api_id"],
        set_={
            "lu_le": now,
            "joueurs": len(lignes),
            "tentatives": BzzHeatmapLecture.tentatives + 1,
        },
    ))


async def sync_heatmaps(
    session: AsyncSession, client: Any, limite: int = 150, now: datetime | None = None
) -> tuple[int, int, int]:
    """Un passage. Rend (matchs avec heatmaps, matchs vides, echecs).

    Un echec reseau n'est pas note : le match sera relu au passage suivant.
    """
    now = now or datetime.now(UTC)
    ids = (await session.execute(requete_a_lire(now, limite))).scalars().all()
    pleins = vides = echecs = d_affilee = 0
    for i, event_api_id in enumerate(ids, 1):
        try:
            data = await client.get_page(f"/api/v2/events/{event_api_id}/heatmaps/")
        except BzzoiroQuotaExhausted:
            break
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
                data = None  # match inconnu de l'API v2 : compte comme vide
            else:
                echecs += 1
                d_affilee += 1
                logger.warning("Heatmaps du match %s illisibles : %s", event_api_id, exc)
                if d_affilee >= MAX_ECHECS:
                    logger.error("Heatmaps : %d echecs d'affilee, passage arrete", d_affilee)
                    break
                continue
        d_affilee = 0
        lignes = lire_heatmaps(event_api_id, data)
        await _enregistrer(session, event_api_id, lignes, now)
        pleins += bool(lignes)
        vides += not lignes
        if i % 25 == 0:
            await session.commit()
    await session.commit()
    if ids:
        logger.info("Heatmaps : %d matchs / %d vides / %d echecs", pleins, vides, echecs)
    return pleins, vides, echecs
