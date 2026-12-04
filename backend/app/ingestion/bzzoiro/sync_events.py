"""Sync bzz_events — calendrier, statut et score des matchs (API Bzzoiro v2).

Bzzoiro a retire son API v1 le 04/12/2026 vers 6 h 15 (Paris) : /api/events/
repond 410 Gone. La v2 (/api/v2/events/) garde les memes identifiants de
match, de championnat et de club, mais :
  - les cles sont a plat (`id`, `league_id`, `home_team_id`, `away_team_id`) ;
  - le filtre de championnat s'appelle `league_id` (un parametre inconnu
    rend 400) ;
  - la liste ne porte plus ni xG, ni cotes, ni tirs, ni compos. Ces blocs
    viennent des endpoints par match (`sync_match_detail`), qui les ecrivent
    dans les memes colonnes. La synchro du calendrier ne doit donc JAMAIS les
    ecraser : elle ne met a jour que les champs qu'elle lit.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.bzzoiro.client import BzzoiroClient
from app.ingestion.bzzoiro.constants import TARGET_LEAGUE_INTERNAL_ID_LIST
from app.models.bzzoiro import BzzEvent
from app.services.season_service import current_season, season_start

logger = logging.getLogger(__name__)

EVENTS_PATH = "/api/v2/events/"
# Taille de page maximale acceptee par la v2 (50 par defaut) : 4 fois moins d'appels.
PAGE_V2 = 200

# Champs de la liste v2 recopies tels quels dans bzz_events.
_CHAMPS_DIRECTS = (
    "event_date", "status", "period", "current_minute", "round_number",
    "home_score", "away_score", "home_score_ht", "away_score_ht",
)

# Sentinelle de la reconciliation (voir `_reconcilier`). Si une fenetre rend
# moins que cette part de ce qu'on a en base, on ne supprime rien : une source
# partiellement muette ne doit jamais pouvoir vider le calendrier.
PART_MINIMALE_RENDUE = 0.5


def valeurs_match(row: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """Ligne bzz_events tiree d'un match de /api/v2/events/. None sans identifiant.

    Seuls les champs que porte la liste sont rendus : l'upsert ne touche pas
    aux xG, tirs, incidents et compos ecrits par `sync_match_detail`.
    """
    api_id = row.get("id")
    if not api_id:
        return None
    event_date_raw = row.get("event_date")
    values: dict[str, Any] = {
        "api_id": api_id,
        "league_api_id": row.get("league_id"),
        "home_team_api_id": row.get("home_team_id"),
        "away_team_api_id": row.get("away_team_id"),
        **{k: row.get(k) for k in _CHAMPS_DIRECTS},
        "synced_at": now,
    }
    values["event_date"] = (
        datetime.fromisoformat(event_date_raw.replace("Z", "+00:00"))
        if event_date_raw else None
    )
    return values


async def _reconcilier(
    session: AsyncSession,
    *,
    league_api_ids: set[int],
    api_ids_rendus: set[int],
    debut: datetime,
    fin: datetime,
) -> int:
    """Retire les matchs A VENIR que la source ne rend plus.

    Pourquoi. `sync_events` n'a longtemps fait qu'ajouter et mettre a jour :
    une ligne ecrite un jour restait en base pour toujours, meme quand Bzzoiro
    cessait de la publier. Le 29/08/2026, la C1 a rendu un calendrier
    provisoire de 144 matchs pour la premiere journee ; le 07/09 elle rendait
    les 18 vrais matchs, avec d'autres identifiants. Faute de reconciliation,
    les deux versions ont coexiste : le calendrier et le calculateur
    affichaient Real Madrid disputant huit matchs au meme coup d'envoi, et
    3 582 cotes plus 523 recommandations se sont accrochees a des matchs qui
    n'existaient pas.

    Perimetre volontairement etroit :
      - uniquement les matchs NON COMMENCES. Un match joue porte des
        statistiques et des paris regles ; il ne disparait jamais, meme si la
        source cesse de le publier.
      - uniquement la fenetre et les competitions effectivement interrogees.
        Ce qui n'a pas ete demande ne peut pas etre juge absent.

    Sentinelle : si la source rend moins de `PART_MINIMALE_RENDUE` de ce que
    porte la fenetre, on ne supprime RIEN et on le signale. Une API a moitie
    muette ne doit jamais pouvoir vider le calendrier — c'est la meme regle que
    la sentinelle des clubs KO de la synchro d'effectifs.
    """
    if not league_api_ids:
        return 0

    existants = set((await session.execute(
        select(BzzEvent.api_id).where(
            BzzEvent.league_api_id.in_(league_api_ids),
            BzzEvent.event_date >= debut,
            BzzEvent.event_date <= fin,
            BzzEvent.status == "notstarted",
        )
    )).scalars().all())

    perimes = existants - api_ids_rendus
    if not perimes:
        return 0

    if existants and len(existants - perimes) < len(existants) * PART_MINIMALE_RENDUE:
        logger.error(
            "sync_events: reconciliation ANNULEE — la source ne rend que %d des "
            "%d matchs a venir de la fenetre (%d seraient supprimes). Source "
            "probablement partielle : aucune suppression.",
            len(existants - perimes), len(existants), len(perimes),
        )
        return 0

    await session.execute(
        delete(BzzEvent).where(BzzEvent.api_id.in_(perimes))
    )
    logger.warning(
        "sync_events: %d match(s) a venir retire(s), plus publie(s) par la "
        "source sur la fenetre %s → %s.",
        len(perimes), debut.date(), fin.date(),
    )
    return len(perimes)


async def sync_events(
    session: AsyncSession,
    client: BzzoiroClient,
    days_back: int = 3,
    days_forward: int = 14,
    league_internal_ids: list[int] | None = None,
    full_season: bool = False,
) -> int:
    """Sync events for the given leagues within the date window.

    Args:
        days_back: How many past days to fetch (ignored if full_season=True).
        days_forward: How many future days to fetch.
        league_internal_ids: Bzzoiro league ids passed as ?league_id= filter.
                             Defaults to all 6 target leagues.
                             NOTE: these are internal_ids, NOT api_ids.
        full_season: If True, fetches the entire current season from its start date
                     (resolved via season_service).
    """
    if league_internal_ids is None:
        league_internal_ids = TARGET_LEAGUE_INTERNAL_ID_LIST

    now = datetime.now(UTC)
    if full_season:
        date_from = season_start(await current_season(session)).isoformat()
    else:
        date_from = (now - timedelta(days=days_back)).strftime("%Y-%m-%d")
    date_to = (now + timedelta(days=days_forward)).strftime("%Y-%m-%d")

    logger.info(
        "Syncing events: %s → %s for %d leagues (full_season=%s)",
        date_from, date_to, len(league_internal_ids), full_season,
    )

    all_rows: list[dict] = []
    for internal_id in league_internal_ids:
        league_rows = await client.get_all(
            EVENTS_PATH,
            params={
                "date_from": date_from, "date_to": date_to,
                "league_id": internal_id, "limit": PAGE_V2,
            },
        )
        logger.info("  League internal_id=%d: %d events fetched", internal_id, len(league_rows))
        all_rows.extend(league_rows)

    count = 0
    api_ids_rendus: set[int] = set()
    leagues_rendues: set[int] = set()
    for row in all_rows:
        values = valeurs_match(row, now)
        if values is None:
            logger.warning("Skipping event row without id: %s", list(row.keys()))
            continue
        api_id = values["api_id"]
        stmt = pg_insert(BzzEvent).values(**values).on_conflict_do_update(
            index_elements=["api_id"],
            set_={k: v for k, v in values.items() if k != "api_id"},
        )
        await session.execute(stmt)
        count += 1
        api_ids_rendus.add(api_id)
        if values["league_api_id"] is not None:
            leagues_rendues.add(values["league_api_id"])

    # La source fait autorite sur ce qui EXISTE, pas seulement sur ce qui
    # change : un match qu'elle ne publie plus doit disparaitre de chez nous.
    retires = await _reconcilier(
        session,
        league_api_ids=leagues_rendues,
        api_ids_rendus=api_ids_rendus,
        debut=datetime.fromisoformat(date_from).replace(tzinfo=UTC),
        fin=datetime.fromisoformat(date_to).replace(tzinfo=UTC) + timedelta(days=1),
    )

    await session.commit()
    logger.info("Synced %d events total (%d retire(s))", count, retires)
    return count
