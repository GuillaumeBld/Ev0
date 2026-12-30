"""Lecture des dispositions FotMob collectees (controle et mesure)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models.fixtures import Fixture
from app.models.fotmob import FotmobLineup, FotmobMatch, FotmobPlayer
from app.services.competitions import competition_name

router = APIRouter(prefix="/dispositions", tags=["dispositions"])


@router.get("/etat")
async def etat_collecte(session: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Ou en est la collecte, championnat par championnat."""
    championnats: dict[int | None, dict[str, Any]] = {}

    def ligne(cid: int | None) -> dict[str, Any]:
        return championnats.setdefault(cid, {
            "competition_api_id": cid, "competition_name": competition_name(cid),
            "matchs": {}, "avec_probable": 0, "avec_officielle": 0,
        })

    for cid, etat, n in (await session.execute(
        select(Fixture.competition_api_id, FotmobMatch.etat, func.count())
        .join(Fixture, Fixture.id == FotmobMatch.fixture_id)
        .group_by(Fixture.competition_api_id, FotmobMatch.etat)
    )).all():
        ligne(cid)["matchs"][etat] = n
    for cid, nature, n in (await session.execute(
        select(Fixture.competition_api_id, FotmobLineup.lineup_type,
               func.count(func.distinct(FotmobLineup.fixture_id)))
        .join(Fixture, Fixture.id == FotmobLineup.fixture_id)
        .group_by(Fixture.competition_api_id, FotmobLineup.lineup_type)
    )).all():
        ligne(cid)["avec_officielle" if nature == "official" else "avec_probable"] = n

    return {
        "derniere_lecture": (await session.execute(
            select(func.max(FotmobMatch.lu_utc)))).scalar_one_or_none(),
        "joueurs_relies": (await session.execute(
            select(func.count()).select_from(FotmobPlayer))).scalar_one(),
        "championnats": sorted(
            championnats.values(), key=lambda c: c["competition_name"] or ""),
    }


@router.get("/{fixture_id}")
async def dispositions_match(
    fixture_id: int, session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Toutes les versions des compos d'un match, de la plus ancienne a la derniere."""
    lien = await session.get(FotmobMatch, fixture_id)
    if lien is None:
        raise HTTPException(status_code=404, detail="Match non suivi chez FotMob")
    versions = (await session.execute(
        select(FotmobLineup).where(FotmobLineup.fixture_id == fixture_id)
        .order_by(FotmobLineup.id)
    )).scalars().all()
    return {
        "fixture_id": fixture_id,
        "etat": lien.etat,
        "lu_utc": lien.lu_utc,
        "versions": [
            {
                "is_home": v.is_home,
                "lineup_type": v.lineup_type,
                "formation": v.formation,
                "first_seen_utc": v.first_seen_utc,
                "last_seen_utc": v.last_seen_utc,
                "players": v.players,
            }
            for v in versions
        ],
    }
