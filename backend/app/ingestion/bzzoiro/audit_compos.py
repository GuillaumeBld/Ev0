"""Controle d'apres match des compos officielles.

Pourquoi : une compo officielle fausse fausse tous les calculs du match, et
personne ne doit avoir a la reverifier a la main. Une fois le match joue, les
stats joueurs Bzzoiro disent qui a reellement joue : un titulaire annonce qui
n'a pas joue une minute est une erreur certaine (Schalke-Dortmund du 06/12 :
Anton annonce, Mane a joue).

Le controle est volontairement a sens unique. "A joue" se lit dans les stats
joueurs ; "etait titulaire" ne s'y lit pas (un entrant a aussi des minutes).
On ne signale donc que l'erreur prouvee : titulaire annonce, zero minute.

Une alerte par match, une seule fois (memoire Redis 7 jours).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html import escape

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Matchs termines depuis moins de 2 jours : les stats joueurs arrivent dans
# l'heure ou les heures qui suivent le coup de sifflet.
FENETRE_AUDIT = timedelta(days=2)
# Feuille de stats trop maigre pour conclure (petits championnats) : moins de
# 11 joueurs avec des minutes pour l'equipe, on ne juge pas.
MIN_JOUEURS_AVEC_MINUTES = 11
CLE_DEJA_VU = "audit_compo:{fixture_id}"
TTL_DEJA_VU = 7 * 24 * 3600


@dataclass
class EcartCompo:
    fixture_id: int
    match: str
    equipe: str
    absents: list[str] = field(default_factory=list)


async def ecarts_compos_officielles(
    session: AsyncSession, maintenant: datetime | None = None
) -> list[EcartCompo]:
    """Titulaires annonces en officielle qui n'ont pas joue, par equipe."""
    from app.models.bzzoiro import BzzEvent, BzzPlayerMatchStat
    from app.models.fixtures import Fixture
    from app.models.lineups import TeamLineup, TeamLineupPlayer

    maintenant = maintenant or datetime.now(UTC)
    matchs = (await session.execute(
        select(BzzEvent.api_id, Fixture.id, Fixture.home_team, Fixture.away_team)
        .join(Fixture, Fixture.external_id == func.concat("bzz_", BzzEvent.api_id))
        .where(
            BzzEvent.status == "finished",
            BzzEvent.event_date >= maintenant - FENETRE_AUDIT,
        )
    )).all()

    ecarts: list[EcartCompo] = []
    for event_api_id, fixture_id, home, away in matchs:
        compos = (await session.execute(
            select(TeamLineup.team, TeamLineupPlayer.player_api_id, TeamLineupPlayer.player_name)
            .join(TeamLineupPlayer, TeamLineupPlayer.lineup_id == TeamLineup.id)
            .where(
                TeamLineup.fixture_id == fixture_id,
                TeamLineup.lineup_type == "official",
                TeamLineupPlayer.is_starter.is_(True),
            )
        )).all()
        if not compos:
            continue

        stats = (await session.execute(
            select(BzzPlayerMatchStat.player_api_id, BzzPlayerMatchStat.is_home)
            .where(
                BzzPlayerMatchStat.event_api_id == event_api_id,
                BzzPlayerMatchStat.minutes_played > 0,
            )
        )).all()
        ont_joue = {pid for pid, _ in stats}
        par_cote = {True: 0, False: 0}
        for _, is_home in stats:
            if is_home is not None:
                par_cote[is_home] += 1

        for equipe, is_home in ((home, True), (away, False)):
            if par_cote[is_home] < MIN_JOUEURS_AVEC_MINUTES:
                continue
            absents = [
                nom or str(pid)
                for team, pid, nom in compos
                if team == equipe and pid is not None and pid not in ont_joue
            ]
            if absents:
                ecarts.append(EcartCompo(
                    fixture_id=fixture_id, match=f"{home} - {away}",
                    equipe=equipe, absents=absents,
                ))
    return ecarts


def message_ecarts(ecarts: list[EcartCompo]) -> str:
    lignes = ["<b>Compos officielles fausses</b> (titulaire annoncé, n'a pas joué)"]
    for e in ecarts:
        lignes.append(
            f"• {escape(e.match)} — {escape(e.equipe)} : {escape(', '.join(e.absents))}"
        )
    return "\n".join(lignes)


async def auditer_compos_officielles(session: AsyncSession) -> int:
    """Alerte Telegram (canal incidents) pour chaque nouvel ecart. Rend le nombre signale."""
    from app.alerts import send_alert
    from app.cache import cache_get, cache_set

    ecarts = await ecarts_compos_officielles(session)
    nouveaux = []
    for e in ecarts:
        cle = CLE_DEJA_VU.format(fixture_id=e.fixture_id) + f":{e.equipe}"
        if await cache_get(cle):
            continue
        nouveaux.append((cle, e))

    if nouveaux:
        envoye = await send_alert(message_ecarts([e for _, e in nouveaux]), "incidents")
        for e in (e for _, e in nouveaux):
            logger.warning(
                "Compo officielle fausse : %s, %s, absents %s", e.match, e.equipe, e.absents
            )
        if envoye:
            for cle, _ in nouveaux:
                await cache_set(cle, True, ttl_seconds=TTL_DEJA_VU)
    return len(nouveaux)
