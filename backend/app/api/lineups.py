# backend/app/api/lineups.py
"""API CRUD pour les compositions d'équipe."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._badges import MatchBadges, badge_fields_for_fixtures
from app.db import get_db
from app.ingestion.lineup_resolver import MANUAL_TYPES, resolve_lineup
from app.ingestion.ps3838.anchor import _fold
from app.models.bzz_lineup_slots import BzzLineupSlot
from app.models.bzzoiro import BzzEvent, BzzPlayer
from app.models.canonical_teams import CanonicalTeam
from app.models.fixtures import Fixture
from app.models.lineups import TeamLineup, TeamLineupPlayer
from app.models.wc2026_lineups import WC2026ExpectedLineup, WC2026ExpectedLineupPlayer
from app.services.competitions import is_wc2026_fixture

logger = logging.getLogger(__name__)

router = APIRouter(tags=["lineups"])

# Nom Bzzoiro (anglais, fixture.home/away_team) → nom nation français (wc2026_expected_lineups)
_TEAM_TO_NATION: dict[str, str] = {
    "Algeria":                "Algérie",
    "Argentina":              "Argentine",
    "Australia":              "Australie",
    "Austria":                "Autriche",
    "Belgium":                "Belgique",
    "Bosnia and Herzegovina": "Bosnie-Herzégovine",
    "Bosnia & Herzegovina":   "Bosnie-Herzégovine",
    "Brazil":                 "Brésil",
    "Cabo Verde":             "Cap-Vert",
    "Canada":                 "Canada",
    "Colombia":               "Colombie",
    "Croatia":                "Croatie",
    "Curaçao":                "Curaçao",
    "Czechia":                "République Tchèque",
    "Czech Republic":         "République Tchèque",
    "Côte d'Ivoire":          "Côte d'Ivoire",
    "DR Congo":               "RD Congo",
    "Ecuador":                "Équateur",
    "Egypt":                  "Égypte",
    "England":                "Angleterre",
    "France":                 "France",
    "Germany":                "Allemagne",
    "Ghana":                  "Ghana",
    "Haiti":                  "Haïti",
    "Iran":                   "Iran",
    "Iraq":                   "Irak",
    "Ivory Coast":            "Côte d'Ivoire",
    "Japan":                  "Japon",
    "Jordan":                 "Jordanie",
    "Mexico":                 "Mexique",
    "Morocco":                "Maroc",
    "Netherlands":            "Pays-Bas",
    "New Zealand":            "Nouvelle-Zélande",
    "Norway":                 "Norvège",
    "Panama":                 "Panama",
    "Paraguay":               "Paraguay",
    "Portugal":               "Portugal",
    "Qatar":                  "Qatar",
    "Saudi Arabia":           "Arabie Saoudite",
    "Scotland":               "Écosse",
    "Senegal":                "Sénégal",
    "South Africa":           "Afrique du Sud",
    "South Korea":            "Corée du Sud",
    "Spain":                  "Espagne",
    "Sweden":                 "Suède",
    "Switzerland":            "Suisse",
    "Tunisia":                "Tunisie",
    "Turkey":                 "Turquie",
    "Türkiye":                "Turquie",
    "USA":                    "États-Unis",
    "United States":          "États-Unis",
    "Uruguay":                "Uruguay",
    "Uzbekistan":             "Ouzbékistan",
}

# Priorité des contextes : le plus petit = le plus récent (dernier match connu)
_CONTEXT_PRIORITY: dict[str, int] = {
    "final":      0,
    "3rd_place":  1,
    "sf":         2,
    "qf":         3,
    "r16":        4,
    "r32":        5,
    "matchday_3": 6,
    "matchday_2": 7,
    "matchday_1": 8,
    "default":    9,
}


# ── Schemas ────────────────────────────────────────────────────────────────

class LineupPlayerIn(BaseModel):
    player_name: str
    position: str       # GK | DEF | MID | FWD
    is_starter: bool = True
    jersey_number: int | None = None
    # Identifiant Atlas (bzz_players.api_id) : c'est lui qui désigne le
    # titulaire pour le calcul. Une compo sans identifiants est ignorée.
    player_api_id: int | None = None


class LineupIn(BaseModel):
    fixture_id: int
    team: str
    players: list[LineupPlayerIn]


class LineupPlayerOut(BaseModel):
    player_name: str
    position: str
    is_starter: bool
    jersey_number: int | None
    is_striker: bool = False
    # Identifiant Atlas (bzz_players.api_id) ; None = joueur non relié, pas de lien fiche.
    player_api_id: int | None = None


class LineupOut(BaseModel):
    lineup_id: int | None
    lineup_type: str
    team: str
    players: list[LineupPlayerOut]
    # Titulaires de champ par identifiant (bzz_players.api_id), lus sur la
    # compo Bzzoiro du match. C'est ce que le calculateur envoie au moteur de
    # compo : jamais les noms. None quand la compo n'a pas d'origine Bzzoiro
    # (compo saisie à la main) ; le gardien est exclu (pas coté buteur).
    starter_ids: list[int] | None = None
    # L'autre compo du match, pour basculer dans le calculateur : ta compo
    # enregistree quand l'officielle (ou la probable Bzzoiro) est retenue, et
    # inversement. None s'il n'y en a pas (ou sans identifiants).
    alternative: LineupOut | None = None


class FixtureLineupsOut(MatchBadges):
    fixture_id: int
    home_team: str
    away_team: str
    home: LineupOut | None
    away: LineupOut | None


# ── Helpers ────────────────────────────────────────────────────────────────

async def _hydrate_strikers(
    players: list[TeamLineupPlayer], session: AsyncSession
) -> list[LineupPlayerOut]:
    """Enrichit chaque joueur avec is_striker déduit de la position Bzzoiro (F = attaquant)."""
    names = [p.player_name for p in players]
    result = await session.execute(
        select(BzzPlayer.name, BzzPlayer.position).where(BzzPlayer.name.in_(names))
    )
    striker_map = {row.name: (row.position == "F") for row in result}
    return [
        LineupPlayerOut(
            player_name=p.player_name,
            position=p.position,
            is_starter=p.is_starter,
            jersey_number=p.jersey_number,
            is_striker=striker_map.get(p.player_name, False),
            player_api_id=getattr(p, "player_api_id", None),
        )
        for p in players
    ]


async def _resolve_wc2026_lineup(team: str, session: AsyncSession) -> LineupOut | None:
    """Fallback WC2026 : lit wc2026_expected_lineups pour la nation correspondant à team.

    Choisit le contexte le plus récent disponible (final > sf > qf > … > matchday_1).
    Retourne None si aucune entrée n'existe pour cette nation.
    """
    nation = _TEAM_TO_NATION.get(team, team)
    lineups_res = await session.execute(
        select(WC2026ExpectedLineup).where(WC2026ExpectedLineup.nation == nation)
    )
    lineups = lineups_res.scalars().all()
    if not lineups:
        return None

    best = min(lineups, key=lambda lu: _CONTEXT_PRIORITY.get(lu.context, 99))

    players_res = await session.execute(
        select(WC2026ExpectedLineupPlayer)
        .where(WC2026ExpectedLineupPlayer.lineup_id == best.id)
        .order_by(
            WC2026ExpectedLineupPlayer.is_starter.desc(),
            WC2026ExpectedLineupPlayer.line_index,
            WC2026ExpectedLineupPlayer.slot_index,
        )
    )
    players = players_res.scalars().all()
    if not players:
        return None

    return LineupOut(
        lineup_id=best.id,
        lineup_type="last_known",
        team=team,
        players=[
            LineupPlayerOut(
                player_name=p.player_name,
                position=p.position,
                is_starter=p.is_starter,
                jersey_number=None,
                is_striker=(p.position == "FWD"),
            )
            for p in players
        ],
    )


async def _starter_ids_for_lineup(
    lineup_id: int | None, session: AsyncSession
) -> list[int] | None:
    """Identifiants des titulaires de champ d'une compo.

    Compo enregistrée (saisie manuelle) : team_lineup_players.player_api_id.
    Compo d'origine Bzzoiro : bzz_lineup_slots (compo de bzz_events.lineups
    résolue joueur par joueur), à défaut les "id" bruts de bzz_events.lineups.
    Une place sans identifiant est journalisée, jamais rapprochée par nom.
    Pas d'alerte ici (simple chargement de page) : les alertes restent sur le
    chemin du calcul.
    """
    if lineup_id is None:
        return None
    lineup = await session.get(TeamLineup, lineup_id)
    if lineup is None:
        return None
    if lineup.lineup_type in MANUAL_TYPES or lineup.lineup_type in ("official", "bzzoiro"):
        res = await session.execute(
            select(TeamLineupPlayer).where(TeamLineupPlayer.lineup_id == lineup_id)
        )
        starters = [
            p for p in res.scalars().all() if p.is_starter and p.position != "GK"
        ]
        ids = [p.player_api_id for p in starters if p.player_api_id is not None]
        if lineup.lineup_type in MANUAL_TYPES:
            if len(ids) < len(starters):
                logger.warning(
                    "compo %s %s : %d titulaire(s) sans identifiant",
                    lineup.lineup_type, lineup.team, len(starters) - len(ids),
                )
            return ids or None
        # Compo Bzzoiro enregistree avec ses identifiants (API v2) : directe.
        if ids:
            return ids
    fx = await session.get(Fixture, lineup.fixture_id)
    ext = (getattr(fx, "external_id", None) or "").removeprefix("bzz_")
    if fx is None or not ext.isdigit():
        return None
    event_api_id = int(ext)
    is_home = lineup.team == fx.home_team

    slots_res = await session.execute(
        select(BzzLineupSlot)
        .where(
            BzzLineupSlot.event_api_id == event_api_id,
            BzzLineupSlot.is_home.is_(is_home),
            BzzLineupSlot.is_starter.is_(True),
        )
        .order_by(BzzLineupSlot.slot)
    )
    places = [
        (s.player_api_id, s.position, s.player_name) for s in slots_res.scalars().all()
    ]
    if not places:
        event = (
            await session.execute(select(BzzEvent).where(BzzEvent.api_id == event_api_id))
        ).scalar_one_or_none()
        side = ((getattr(event, "lineups", None) or {}).get("home" if is_home else "away")) or {}
        places = [
            (int(p["id"]) if p.get("id") else None, p.get("position"), p.get("name"))
            for p in side.get("players") or []
        ]
    if not places:
        return None

    champ = [p for p in places if (p[1] or "").strip().upper() not in ("G", "GK")]
    unresolved = [name for pid, _pos, name in champ if pid is None]
    if unresolved:
        logger.warning(
            "compo %s (match %s) : %d titulaire(s) sans identifiant : %s",
            lineup.team, fx.id, len(unresolved), unresolved,
        )
    return [pid for pid, _pos, _name in champ if pid is not None]


# Compo retenue -> types de l'autre compo proposee en bascule.
_ALTERNATIVES: dict[str, tuple[str, ...]] = {
    "official": ("probable_manual",),
    "bzzoiro": ("probable_manual",),
    "probable_manual": ("official", "bzzoiro"),
}


async def _alternative_lineup(
    fixture_id: int, team: str, retenue: str, session: AsyncSession
) -> LineupOut | None:
    """L'autre compo du match pour cette equipe (voir _ALTERNATIVES), la
    meilleure par priorite, avec ses titulaires identifies. None sinon."""
    from app.ingestion.lineup_resolver import PRIORITY, manual_lineup_has_ids

    types = _ALTERNATIVES.get(retenue)
    if not types:
        return None
    rows = (await session.execute(
        select(TeamLineup).where(
            TeamLineup.fixture_id == fixture_id,
            TeamLineup.team == team,
            TeamLineup.lineup_type.in_(list(types)),
        )
    )).scalars().all()
    for lu in sorted(rows, key=lambda x: PRIORITY.get(x.lineup_type, 99)):
        players = (await session.execute(
            select(TeamLineupPlayer).where(TeamLineupPlayer.lineup_id == lu.id)
        )).scalars().all()
        if lu.lineup_type in MANUAL_TYPES and not manual_lineup_has_ids(players):
            continue
        ids = await _starter_ids_for_lineup(lu.id, session)
        if not ids:
            continue
        return LineupOut(
            lineup_id=lu.id,
            lineup_type=lu.lineup_type,
            team=team,
            players=await _hydrate_strikers(players, session),
            starter_ids=ids,
        )
    return None


class TeamLineupStatus(BaseModel):
    # Compo retenue pour l'equipe (meme priorite que le calcul) :
    # official | probable_manual | bzzoiro | probable_statshub
    lineup_type: str
    # Heure de publication chez Bzzoiro (officielle) ou d'enregistrement.
    published_at: str | None = None


class FixtureLineupStatus(BaseModel):
    fixture_id: int
    home: TeamLineupStatus | None
    away: TeamLineupStatus | None


@router.get("/lineups/status", response_model=list[FixtureLineupStatus])
async def get_lineups_status(
    hours: int = 72, session: AsyncSession = Depends(get_db)
):
    """Etat des compos de tous les matchs a venir (et en cours depuis moins de
    2 h), en une requete : alimente le tableau des compos.

    Une compo saisie a la main sans identifiants est ignoree, comme dans
    resolve_lineup : elle ne sert pas au calcul.
    """
    from datetime import UTC, datetime, timedelta

    from app.ingestion.lineup_resolver import PRIORITY

    maintenant = datetime.now(UTC)
    hours = max(1, min(hours, 24 * 14))
    rows = (await session.execute(
        select(
            Fixture.id, Fixture.home_team, Fixture.away_team,
            TeamLineup.team, TeamLineup.lineup_type,
            TeamLineup.published_at, TeamLineup.created_at, TeamLineup.updated_at,
            func.count(TeamLineupPlayer.id).filter(TeamLineupPlayer.is_starter.is_(True)),
            func.count(TeamLineupPlayer.player_api_id).filter(TeamLineupPlayer.is_starter.is_(True)),
        )
        .join(TeamLineup, TeamLineup.fixture_id == Fixture.id)
        .join(TeamLineupPlayer, TeamLineupPlayer.lineup_id == TeamLineup.id, isouter=True)
        .where(
            Fixture.kickoff_utc > maintenant - timedelta(hours=2),
            Fixture.kickoff_utc <= maintenant + timedelta(hours=hours),
            TeamLineup.lineup_type.in_(list(PRIORITY)),
        )
        .group_by(Fixture.id, TeamLineup.id)
    )).all()

    meilleures: dict[tuple[int, str], tuple[int, TeamLineupStatus]] = {}
    equipes: dict[int, tuple[str, str]] = {}
    for fid, home, away, team, ltype, pub, created, updated, titulaires, avec_id in rows:
        equipes[fid] = (home, away)
        if not titulaires or (ltype in MANUAL_TYPES and not avec_id):
            continue
        rang = PRIORITY.get(ltype, 99)
        quand = pub or updated or created
        cur = meilleures.get((fid, team))
        if cur is None or rang < cur[0]:
            meilleures[(fid, team)] = (rang, TeamLineupStatus(
                lineup_type=ltype, published_at=quand.isoformat() if quand else None))

    out = []
    for fid, (home, away) in equipes.items():
        h = meilleures.get((fid, home))
        a = meilleures.get((fid, away))
        if h or a:
            out.append(FixtureLineupStatus(
                fixture_id=fid, home=h[1] if h else None, away=a[1] if a else None))
    return out


# ── Routes ─────────────────────────────────────────────────────────────────
# NOTE: route ordering matters — static segments (e.g. "team-players") must
# be declared before dynamic segments (e.g. {lineup_id}) on the same prefix
# to avoid FastAPI routing the static path to the dynamic handler.

@router.get("/lineups/fixture/{fixture_id}", response_model=FixtureLineupsOut)
async def get_fixture_lineups(
    fixture_id: str, session: AsyncSession = Depends(get_db)
):
    try:
        fx = await session.get(Fixture, int(fixture_id))
    except ValueError:
        fx = None
    if fx is None:
        result = await session.execute(
            select(Fixture).where(Fixture.external_id == fixture_id)
        )
        fx = result.scalar_one_or_none()
    if fx is None:
        raise HTTPException(status_code=404, detail="Fixture not found")
    fixture_id = fx.id

    home_res = await resolve_lineup(fixture_id, fx.home_team, session)
    away_res = await resolve_lineup(fixture_id, fx.away_team, session)

    home_out = None
    if home_res:
        home_players = await _hydrate_strikers(home_res.players, session)
        home_out = LineupOut(
            lineup_id=home_res.lineup_id,
            lineup_type=home_res.lineup_type,
            team=home_res.team,
            players=home_players,
            starter_ids=await _starter_ids_for_lineup(home_res.lineup_id, session),
            alternative=await _alternative_lineup(
                fixture_id, home_res.team, home_res.lineup_type, session),
        )

    away_out = None
    if away_res:
        away_players = await _hydrate_strikers(away_res.players, session)
        away_out = LineupOut(
            lineup_id=away_res.lineup_id,
            lineup_type=away_res.lineup_type,
            team=away_res.team,
            players=away_players,
            starter_ids=await _starter_ids_for_lineup(away_res.lineup_id, session),
            alternative=await _alternative_lineup(
                fixture_id, away_res.team, away_res.lineup_type, session),
        )

    # Fallback WC2026 : si resolve_lineup n'a rien trouvé, on tire la dernière
    # compo connue depuis wc2026_expected_lineups (peuplée par sync_bzzoiro_lineups).
    if is_wc2026_fixture(fx):
        if home_out is None:
            home_out = await _resolve_wc2026_lineup(fx.home_team, session)
        if away_out is None:
            away_out = await _resolve_wc2026_lineup(fx.away_team, session)

    return FixtureLineupsOut(
        fixture_id=fixture_id,
        home_team=fx.home_team,
        away_team=fx.away_team,
        home=home_out,
        away=away_out,
        **(await badge_fields_for_fixtures(session, [fx]))[fx.id],
    )


# Static segment "team-players" must come BEFORE any dynamic {lineup_id} GET
# route (if one is added later) to avoid shadowing.
def _norm(name: str | None) -> str:
    """Nom replié et espaces compactés, pour comparaison d'équipes."""
    return " ".join(_fold(name or "").split())


async def resolve_team_bzz_id(team: str, session: AsyncSession) -> int | None:
    """Résout un nom d'équipe vers son identifiant Bzzoiro.

    Passe exclusivement par canonical_teams : bzz_teams.name et
    bzz_players.current_team_name relèvent d'un autre espace d'identifiants
    et sont faux pour de nombreux clubs (les joueurs du Barça y portent
    current_team_name = "Saint George").

    Le repliage se fait des deux côtés en Python : _fold remplace la
    ponctuation par des espaces ("Paris Saint-Germain" → "paris saint
    germain"), ce qu'aucune fonction SQL ne reproduit. Comparer à
    lower(unaccent(...)) laisserait le tiret et ne résoudrait jamais le PSG.
    La table ne compte qu'une centaine de lignes.
    """
    cible = _norm(team)
    if not cible:
        return None

    result = await session.execute(
        select(
            CanonicalTeam.name_fr, CanonicalTeam.name_en, CanonicalTeam.bzz_team_id
        ).where(CanonicalTeam.bzz_team_id.is_not(None))
    )

    for name_fr, name_en, bzz_team_id in result.all():
        if _norm(name_fr) == cible or _norm(name_en) == cible:
            return bzz_team_id

    return None


@router.get("/lineups/team-players/{team}", response_model=list[str])
async def get_team_players(team: str, session: AsyncSession = Depends(get_db)):
    """Retourne l'effectif du club, résolu par identifiant.

    Une équipe absente de canonical_teams rend une liste vide : un effectif
    vide se corrige en complétant la table, alors qu'un effectif emprunté à
    un autre club contaminerait silencieusement les compos.
    """
    bzz_id = await resolve_team_bzz_id(team, session)
    if bzz_id is None:
        logger.warning(
            "team-players : équipe non résolue dans canonical_teams : %s", team
        )
        return []

    result = await session.execute(
        select(BzzPlayer.name)
        .where(BzzPlayer.current_team_api_id == bzz_id)
        .order_by(BzzPlayer.name)
    )
    return [row[0] for row in result]


@router.post("/lineups", status_code=201, response_model=LineupOut)
async def create_lineup(body: LineupIn, session: AsyncSession = Depends(get_db)):
    """Créer ou remplacer une compo probable_manual."""
    fx = await session.get(Fixture, body.fixture_id)
    if fx is None:
        raise HTTPException(status_code=404, detail="Fixture not found")

    existing = await session.execute(
        select(TeamLineup).where(
            TeamLineup.fixture_id == body.fixture_id,
            TeamLineup.team == body.team,
            TeamLineup.lineup_type == "probable_manual",
        )
    )
    old = existing.scalar_one_or_none()
    if old:
        await session.delete(old)
        await session.flush()

    lineup = TeamLineup(
        fixture_id=body.fixture_id,
        team=body.team,
        lineup_type="probable_manual",
        source="manual",
        created_by="user",
    )
    session.add(lineup)
    await session.flush()

    for p in body.players:
        session.add(
            TeamLineupPlayer(
                lineup_id=lineup.id,
                player_name=p.player_name,
                position=p.position,
                is_starter=p.is_starter,
                jersey_number=p.jersey_number,
                player_api_id=p.player_api_id,
            )
        )
    if any(p.is_starter and p.player_api_id is None for p in body.players):
        logger.warning(
            "create_lineup : compo %s (match %s) enregistrée sans identifiants "
            "— elle sera ignorée par la résolution de compo",
            body.team, body.fixture_id,
        )

    await session.commit()

    players_result = await session.execute(
        select(TeamLineupPlayer).where(TeamLineupPlayer.lineup_id == lineup.id)
    )
    players_out = await _hydrate_strikers(players_result.scalars().all(), session)

    return LineupOut(
        lineup_id=lineup.id,
        lineup_type=lineup.lineup_type,
        team=lineup.team,
        players=players_out,
    )


@router.delete("/lineups/{lineup_id}", status_code=204)
async def delete_lineup(lineup_id: int, session: AsyncSession = Depends(get_db)):
    lineup = await session.get(TeamLineup, lineup_id)
    if lineup is None:
        raise HTTPException(status_code=404, detail="Lineup not found")
    if lineup.lineup_type == "official":
        raise HTTPException(status_code=403, detail="Les compos officielles ne peuvent pas être supprimées")
    await session.delete(lineup)
    await session.commit()
