"""Univers Atlas complet : toutes les équipes, championnats, sélections et
joueurs dont on a les données, toutes sources confondues, sans doublon d'équipe.

Pourquoi : l'Atlas n'affichait que les clubs des compétitions suivies via
Bzzoiro. Or on dispose de bien plus : l'annuaire Bzzoiro complet (229 000
joueurs, leurs clubs et sélections) et le portail CSV Transfermarkt (78
championnats, ~1 400 clubs, ~59 000 joueurs avec carrière). Tout doit
apparaître, relié à son identifiant Bzzoiro quand il existe.

Une équipe = UNE ligne `canonical_teams`, qui porte ses identifiants de chaque
source (`bzz_team_id`, `transfermarkt_club_id`) :
- club Bzzoiro (identifiant de /api/events/ = `current_team.id` des joueurs)
  -> rattaché à la ligne qui porte déjà cet id, sinon à une ligne du même pays
  au même nom (clé `cle_club`), sinon créé ;
- club du portail (identifiant Transfermarkt) -> rattaché à la ligne qui porte
  déjà cet id TM, sinon au club Bzzoiro où jouent la majorité de ses joueurs
  déjà identifiés, sinon au même nom dans le même pays, sinon créé ;
- équipe connue d'une seule source hors Bzzoiro : identifiant négatif
  (`bzz_team_id = -tm_club_id`, joueurs `api_id = -tm_id`). Le signe négatif
  marque « hors Bzzoiro » : aucun job Bzzoiro ne les interroge.

Championnats : ceux du registre Bzzoiro (inchangés), ceux du portail inconnus
de Bzzoiro (ids `PORTAL_LEAGUE_BASE + n`), et pour chaque pays un « Autres
clubs » (ids `OTHER_LEAGUE_BASE + n`) qui accueille les clubs sans championnat
connu. Aucun n'entre dans `LEAGUE_REGISTRY` : les jobs Bzzoiro (événements,
segmentation stricte) ne les voient jamais.
"""
from __future__ import annotations

import csv
import io
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, UTC
from typing import Any, AsyncIterator, Iterable

import httpx
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.countries import COUNTRIES, country_iso
from app.ingestion.bzzoiro.league_registry import EXTERNAL_LEAGUE_BASE, KIND_WOMEN, LEAGUE_REGISTRY
from app.ingestion.bzzoiro.sync_players import build_player_values
from app.ingestion.transfermarkt.player_match import _names_compatible
from app.ingestion.transfermarkt.portal_careers import PORTAL_DATA_URL, PORTAL_INDEX_URL, list_league_codes
from app.ingestion.transfermarkt.text_utils import fold_accents
from app.models.bzzoiro import BzzPlayer
from app.models.canonical_teams import CanonicalTeam
from app.models.leagues import League
from app.scripts.rebuild_team_registry import cle_club

logger = logging.getLogger(__name__)

PORTAL_LEAGUE_BASE = EXTERNAL_LEAGUE_BASE
OTHER_LEAGUE_BASE = 20000

# Code portail -> id du registre Bzzoiro quand c'est la même compétition.
PORTAL_TO_REGISTRY: dict[str, int] = {
    "gb1": 1, "es1": 3, "it1": 4, "l1": 5, "fr1": 6, "po1": 2, "nl1": 10, "tr1": 11,
    "be1": 14, "c1": 15, "sc1": 13, "gr1": 24, "pl1": 25, "ro1": 23, "no1": 54,
    "se1": 26, "dk1": 84, "ts1": 99, "bu1": 22, "fi1": 55, "gb2": 12, "es2": 38,
    "it2": 100, "l2": 94, "fr2": 89, "po2": 88, "it3a": 101, "it3b": 102, "it3c": 103,
    "bra1": 9, "sa1": 17, "mls1": 18, "mex1": 19, "jap1": 49, "rsk1": 50, "csl": 52,
    "mar1": 53, "col1": 80, "arg1": 85, "aus1": 104, "a1": 96, "slo1": 109,
    "gb3": 86, "fr3": 105, "bra2": 34, "clpd": 111, "ec1n": 112,
}

# Championnats du portail absents du registre Bzzoiro : (nom, pays anglais, niveau).
PORTAL_ONLY_LEAGUES: dict[str, tuple[str, str, int]] = {
    "sfa1": ("Premier Division", "South Africa", 1),
    "alg1": ("Ligue Professionnelle 1", "Algeria", 1),
    "egy1": ("Premier League", "Egypt", 1),
    "cdn1": ("Canadian Premier League", "Canada", 1),
    "pr1a": ("Primera División", "Paraguay", 1),
    "uru1": ("Primera División", "Uruguay", 1),
    "uae1": ("UAE Pro League", "United Arab Emirates", 1),
    "alb1": ("Kategoria Superiore", "Albania", 1),
    "az1": ("Premier League", "Azerbaijan", 1),
    "bos1": ("Premijer Liga", "Bosnia and Herzegovina", 1),
    "zyp1": ("First Division", "Cyprus", 1),
    "kr1": ("SuperSport HNL", "Croatia", 1),
    "est1": ("Meistriliiga", "Estonia", 1),
    "ge1n": ("Erovnuli Liga", "Georgia", 1),
    "ung1": ("Nemzeti Bajnokság I", "Hungary", 1),
    "ir1": ("Premier Division", "Ireland", 1),
    "nir1": ("NIFL Premiership", "Northern Ireland", 1),
    "is1": ("Besta deild", "Iceland", 1),
    "isr1": ("Ligat Ha'Al", "Israel", 1),
    "let1": ("Virslīga", "Latvia", 1),
    "li1": ("A Lyga", "Lithuania", 1),
    "lux1": ("National Division", "Luxembourg", 1),
    "mal1": ("Premier League", "Malta", 1),
    "wal1": ("Cymru Premier", "Wales", 1),
    "ru1": ("Premier Liga", "Russia", 1),
    "ser1": ("Super Liga", "Serbia", 1),
    "sl1": ("Prva Liga", "Slovenia", 1),
    "ukr1": ("Premier Liga", "Ukraine", 1),
    "l3": ("3. Liga", "Germany", 3),
    "e3g1": ("Primera Federación — Groupe I", "Spain", 3),
    "e3g2": ("Primera Federación — Groupe II", "Spain", 3),
}

_POSITIONS = {"goalkeeper": "G", "defender": "D", "midfield": "M", "attack": "F"}


def portal_league_id(code: str) -> int:
    """Id stable d'un championnat du portail inconnu de Bzzoiro."""
    return PORTAL_LEAGUE_BASE + 1 + sorted(PORTAL_ONLY_LEAGUES).index(code)


def other_league_id(iso: str) -> int:
    """Id stable du « Autres clubs » d'un pays (ISO2)."""
    return OTHER_LEAGUE_BASE + (ord(iso[0]) - 65) * 26 + (ord(iso[1]) - 65)


def is_external_league(league_api_id: int | None) -> bool:
    """Championnat hors registre Bzzoiro (portail ou « Autres clubs »)."""
    return league_api_id is not None and league_api_id >= PORTAL_LEAGUE_BASE


@dataclass
class UniverseReport:
    bzz_players_upserted: int = 0
    clubs_created: int = 0
    clubs_linked_bzz: int = 0
    nations_created: int = 0
    portal_clubs_linked: Counter = field(default_factory=Counter)
    leagues_created: int = 0
    clubs_placed_other: int = 0
    portal_players_linked: int = 0
    portal_players_created: int = 0
    portal_clubs_reconciled: int = 0
    bzz_shadow_duplicates: int = 0
    portal_duplicates_merged: int = 0
    countries_unknown: Counter = field(default_factory=Counter)


# ---------------------------------------------------------------------------
# Annuaires (fonctions pures, testées)
# ---------------------------------------------------------------------------

def build_directories(
    bzz_rows: Iterable[dict[str, Any]],
) -> tuple[dict[int, tuple[str, str | None]], dict[int, tuple[str, str | None]]]:
    """({club_id: (nom, pays)}, {sélection_id: (nom, pays)}) depuis les fiches
    joueurs Bzzoiro. Nom et pays retenus = les plus fréquents. Un id vu comme
    sélection n'est jamais un club."""
    clubs: dict[int, Counter] = defaultdict(Counter)
    nations: dict[int, Counter] = defaultdict(Counter)
    for row in bzz_rows:
        team = row.get("current_team") or {}
        if team.get("id"):
            clubs[team["id"]][(team.get("name") or "", team.get("country"))] += 1
        nat = row.get("national_team") or {}
        if nat.get("id"):
            nations[nat["id"]][(nat.get("name") or "", nat.get("country") or nat.get("name"))] += 1
    nation_dir = {tid: c.most_common(1)[0][0] for tid, c in nations.items()}
    club_dir = {tid: c.most_common(1)[0][0] for tid, c in clubs.items() if tid not in nation_dir}
    return club_dir, nation_dir


def vote_bzz_team(
    tm_player_ids: Iterable[int],
    tm_to_player: dict[int, int],
    player_team: dict[int, int | None],
    *,
    min_players: int = 3,
    min_share: float = 0.5,
) -> int | None:
    """Club Bzzoiro où joue la majorité des joueurs (déjà identifiés) d'un
    club Transfermarkt. None si trop peu de joueurs connus ou pas de majorité."""
    votes: Counter = Counter()
    known = 0
    for tm_id in tm_player_ids:
        pid = tm_to_player.get(tm_id)
        if pid is None:
            continue
        known += 1
        team = player_team.get(pid)
        if team:
            votes[team] += 1
    if known < min_players or not votes:
        return None
    team, n = votes.most_common(1)[0]
    return team if n >= min_players and n / known >= min_share else None


def squad_country(nationalities: Counter | None, *, min_players: int = 3, min_share: float = 0.5) -> str | None:
    """ISO2 de la nationalité majoritaire d'un effectif (au moins la moitié,
    au moins `min_players` joueurs), sinon None."""
    if not nationalities:
        return None
    by_iso: Counter = Counter()
    for nat, n in nationalities.items():
        iso = country_iso(nat)
        if iso:
            by_iso[iso] += n
    if not by_iso:
        return None
    ranked = by_iso.most_common(2)
    iso, n = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0
    total = sum(nationalities.values())
    if n < min_players:
        return None
    # Majorité, ou effectif très international : la nationalité la plus
    # représentée l'emporte si elle pèse au moins le double de la suivante.
    return iso if n / total >= min_share or (n / total >= 0.2 and n >= 2 * second) else None


def age_at(dob: date | None, today: date) -> int | None:
    if dob is None:
        return None
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------

class _Teams:
    """Index des lignes canoniques par identifiant et par (pays, clé de nom)."""

    def __init__(self, rows: list[CanonicalTeam]) -> None:
        self.rows = rows
        self.by_bzz = {r.bzz_team_id: r for r in rows if r.bzz_team_id is not None}
        self.by_tm = {r.transfermarkt_club_id: r for r in rows if r.transfermarkt_club_id is not None}
        self.names = {r.name_fr for r in rows}
        self.by_key: dict[tuple[str | None, str], list[CanonicalTeam]] = defaultdict(list)
        for r in rows:
            self._index(r)

    def _index(self, r: CanonicalTeam) -> None:
        iso = country_iso(r.country)
        for label in {r.name_fr, r.name_en, *(r.aliases or [])}:
            key = cle_club(label)
            if key and r not in self.by_key[(iso, key)]:
                self.by_key[(iso, key)].append(r)

    def find_by_name(self, name: str, country: str | None, *, free: str) -> CanonicalTeam | None:
        """Ligne unique du même pays au même nom, dont l'identifiant `free`
        ('bzz' ou 'tm') n'est pas déjà pris par une autre source."""
        cands = self.by_key.get((country_iso(country), cle_club(name)), [])
        if free == "bzz":
            cands = [c for c in cands if c.bzz_team_id is None or c.bzz_team_id < 0]
        else:
            cands = [c for c in cands if c.transfermarkt_club_id is None]
        return cands[0] if len(cands) == 1 else None

    def unique_name(self, name: str, country: str | None, suffix_id: int) -> str:
        label = name
        if label in self.names:
            label = f"{name} ({country or '?'})"
        if label in self.names:
            label = f"{name} #{suffix_id}"
        self.names.add(label)
        return label

    def add(self, session: AsyncSession, **kw: Any) -> CanonicalTeam:
        row = CanonicalTeam(**kw)
        session.add(row)
        self.rows.append(row)
        if row.bzz_team_id is not None:
            self.by_bzz[row.bzz_team_id] = row
        if row.transfermarkt_club_id is not None:
            self.by_tm[row.transfermarkt_club_id] = row
        self._index(row)
        return row


async def upsert_bzz_players(session: AsyncSession, rows: list[dict[str, Any]]) -> int:
    """Écrit toutes les fiches Bzzoiro (même règle que la synchro par club)."""
    now = datetime.now(UTC)
    values = [v for v in (build_player_values(r, now) for r in rows) if v is not None]
    # Dédoublonne par api_id (une fiche peut apparaître sur deux pages).
    values = list({v["api_id"]: v for v in values}.values())
    for i in range(0, len(values), 1000):
        chunk = values[i:i + 1000]
        ins = pg_insert(BzzPlayer).values(chunk)
        cols = [k for k in chunk[0] if k not in ("api_id", "internal_id")]
        # Une valeur absente de la source ne doit jamais effacer la valeur connue.
        table = BzzPlayer.__table__.c
        update_set = {k: func.coalesce(ins.excluded[k], table[k]) for k in cols}
        update_set["internal_id"] = func.coalesce(BzzPlayer.__table__.c.internal_id, ins.excluded.internal_id)
        await session.execute(ins.on_conflict_do_update(index_elements=["api_id"], set_=update_set))
        await session.commit()
    return len(values)


async def build_universe(
    session: AsyncSession,
    *,
    bzz_rows: list[dict[str, Any]],
    portal: dict[str, list[dict[str, str]]],
    season: str,
    today: date,
) -> UniverseReport:
    report = UniverseReport()

    # 1. Toutes les fiches joueurs Bzzoiro.
    if bzz_rows:
        report.bzz_players_upserted = await upsert_bzz_players(session, bzz_rows)
    club_dir, nation_dir = build_directories(bzz_rows)

    teams = _Teams(list((await session.execute(select(CanonicalTeam))).scalars().all()))

    # 2. Clubs et sélections Bzzoiro : une ligne par identifiant, sans doublon.
    for directory, is_nation in ((nation_dir, True), (club_dir, False)):
        for team_id, (name, country) in directory.items():
            if team_id in teams.by_bzz:
                row = teams.by_bzz[team_id]
                if row.country is None and country:
                    row.country = country
                continue
            row = teams.find_by_name(name, country, free="bzz")
            if row is not None:
                old = row.bzz_team_id
                teams.by_bzz.pop(old, None)
                row.bzz_team_id = team_id
                teams.by_bzz[team_id] = row
                if old is not None and old < 0:
                    await session.execute(
                        update(BzzPlayer).where(BzzPlayer.current_team_api_id == old)
                        .values(current_team_api_id=team_id)
                    )
                report.clubs_linked_bzz += 1
                continue
            teams.add(
                session, name_fr=teams.unique_name(name, country, team_id), name_en=name,
                bzz_team_id=team_id, country=country,
            )
            if is_nation:
                report.nations_created += 1
            else:
                report.clubs_created += 1
    await session.commit()
    nation_ids = set(nation_dir)

    # 3. Clubs du portail : identifiant TM, vote des joueurs, nom, ou création.
    tm_to_player = dict((await session.execute(text("SELECT tm_id, player_api_id FROM player_tm_ids"))).all())
    player_team = dict((await session.execute(select(BzzPlayer.api_id, BzzPlayer.current_team_api_id))).all())
    portal_club_rows: dict[int, CanonicalTeam] = {}
    portal_clubs: dict[int, tuple[str, str | None, list[int], int]] = {}
    leagues_needed: dict[int, tuple[str, str, int, str]] = {}
    for code, rows in portal.items():
        if code in PORTAL_TO_REGISTRY:
            league_id = None  # championnat du registre : géré par la segmentation Bzzoiro
        elif code in PORTAL_ONLY_LEAGUES:
            name, country, level = PORTAL_ONLY_LEAGUES[code]
            league_id = portal_league_id(code)
            leagues_needed[league_id] = (name, country, level, "portal")
        else:
            logger.warning("Univers Atlas : championnat du portail inconnu %r ignoré.", code)
            continue
        country = (
            PORTAL_ONLY_LEAGUES[code][1] if code in PORTAL_ONLY_LEAGUES
            else LEAGUE_REGISTRY[PORTAL_TO_REGISTRY[code]].country
        )
        by_club: dict[int, list[dict[str, str]]] = defaultdict(list)
        for r in rows:
            try:
                by_club[int(r["current_team_id"])].append(r)
            except (KeyError, ValueError):
                continue
        for tm_club_id, members in by_club.items():
            club_name = Counter(m["current_team_name"] for m in members).most_common(1)[0][0]
            row = teams.by_tm.get(tm_club_id)
            how = "tm_id"
            if row is None:
                team_id = vote_bzz_team(
                    (int(m["player_id"]) for m in members), tm_to_player, player_team
                )
                if team_id is not None and team_id in teams.by_bzz and teams.by_bzz[team_id].transfermarkt_club_id is None:
                    row, how = teams.by_bzz[team_id], "joueurs"
            if row is None:
                row = teams.find_by_name(club_name, country, free="tm")
                how = "nom"
            if row is None:
                row = teams.add(
                    session, name_fr=teams.unique_name(club_name, country, -tm_club_id),
                    name_en=club_name, bzz_team_id=-tm_club_id,
                    transfermarkt_club_id=tm_club_id, country=country,
                )
                how = "créé"
            elif row.transfermarkt_club_id is None and tm_club_id not in teams.by_tm:
                row.transfermarkt_club_id = tm_club_id
                teams.by_tm[tm_club_id] = row
            report.portal_clubs_linked[how] += 1
            portal_club_rows[tm_club_id] = row
            if league_id is not None:
                portal_clubs[tm_club_id] = (
                    club_name, country, [int(m["player_id"]) for m in members], league_id,
                )
            if league_id is not None and (row.league_api_id is None or is_external_league(row.league_api_id)):
                row.league_api_id = league_id
                row.season = season
                if country and row.country is None:
                    row.country = country
    await session.commit()

    # 4. « Autres clubs » : tout club sans championnat va sous son pays.
    #    Pays absent chez Bzzoiro -> nationalité majoritaire de l'effectif.
    squad_nats: dict[int, Counter] = defaultdict(Counter)
    for team_id, nat, n in (await session.execute(
        select(BzzPlayer.current_team_api_id, BzzPlayer.nationality, func.count())
        .where(BzzPlayer.current_team_api_id.is_not(None))
        .group_by(BzzPlayer.current_team_api_id, BzzPlayer.nationality)
    )).all():
        squad_nats[team_id][nat] += n
    # Doublons internes à Bzzoiro (deux identifiants, même nom, même pays) :
    # seul l'enregistrement à l'effectif le plus fourni figure au menu.
    squad_size = {tid: sum(c.values()) for tid, c in squad_nats.items()}
    women = {lid for lid, m in LEAGUE_REGISTRY.items() if m.kind == KIND_WOMEN}
    main_of: dict[tuple[str | None, str], CanonicalTeam] = {}
    for row in teams.rows:
        if not row.name_en or row.bzz_team_id is None or row.bzz_team_id <= 0:
            continue
        if row.league_api_id in women:
            continue  # l'équipe féminine homonyme n'éclipse jamais le club
        key = (country_iso(row.country), fold_accents(row.name_en).strip().lower())
        cur = main_of.get(key)
        if cur is None or squad_size.get(row.bzz_team_id, 0) > squad_size.get(cur.bzz_team_id, 0):
            main_of[key] = row
    for row in teams.rows:
        if not row.name_en or row.bzz_team_id is None or row.bzz_team_id <= 0:
            continue
        main = main_of.get((country_iso(row.country), fold_accents(row.name_en).strip().lower()))
        if main is not None and main is not row and row.transfermarkt_club_id is None and (
            row.league_api_id is None or row.league_api_id >= OTHER_LEAGUE_BASE
        ):
            row.league_api_id = None  # hors menu ; ses joueurs restent consultables
            row.season = None
            report.bzz_shadow_duplicates += 1

    for row in teams.rows:
        if row.league_api_id is not None or row.bzz_team_id in nation_ids:
            continue
        if row.name_en and row.bzz_team_id and row.bzz_team_id > 0 and main_of.get(
            (country_iso(row.country), fold_accents(row.name_en).strip().lower())
        ) not in (None, row):
            continue
        iso = country_iso(row.country)
        if iso is None and not row.country:
            iso = squad_country(squad_nats.get(row.bzz_team_id))
            if iso is not None:
                row.country = COUNTRIES[iso][0]
        if iso is None:
            report.countries_unknown[row.country or "?"] += 1
            continue
        league_id = other_league_id(iso)
        leagues_needed.setdefault(league_id, ("Autres clubs", COUNTRIES[iso][0], 9, "other"))
        row.league_api_id = league_id
        row.season = season
        report.clubs_placed_other += 1
    await session.commit()

    # 5. Lignes `leagues` des championnats hors registre.
    existing = set((await session.execute(select(League.id).where(League.id >= PORTAL_LEAGUE_BASE))).scalars().all())
    for league_id, (name, country, level, kind) in sorted(leagues_needed.items()):
        if league_id in existing:
            continue
        session.add(League(
            id=league_id, name=name, country=country,
            tier=str(level), kind="domestic_1" if kind == "portal" and level == 1 else (
                "domestic_2" if kind == "portal" else "other"),
            format="round_robin" if kind == "portal" else "groups",
            expected_count=None, rank=league_id,
        ))  # même forme que `_other_league` pour « Autres clubs »
        report.leagues_created += 1
    await session.commit()

    # 6. Joueurs du portail : identifiant TM posé sur le joueur Bzzoiro
    #    correspondant, sinon joueur créé (hors Bzzoiro).
    tm_known = set(tm_to_player)
    by_team: dict[int, list[BzzPlayer]] = defaultdict(list)
    by_name: dict[str, list[BzzPlayer]] = defaultdict(list)
    for p in (await session.execute(select(BzzPlayer))).scalars().all():
        team = p.loan_team_api_id or p.current_team_api_id
        if team:
            by_team[team].append(p)
        by_name[fold_accents(p.name or "")].append(p)
    taken = set((await session.execute(text("SELECT player_api_id FROM player_tm_ids"))).scalars().all())

    new_links: list[dict[str, Any]] = []
    new_players: list[dict[str, Any]] = []
    moved_players: list[dict[str, Any]] = []
    for code, rows in portal.items():
        for r in rows:
            try:
                tm_id = int(r["player_id"])
                tm_club_id = int(r["current_team_id"])
            except (KeyError, ValueError):
                continue
            row = portal_club_rows.get(tm_club_id)
            if tm_id in tm_known:
                # Joueur hors Bzzoiro déjà créé : il suit son club (transferts).
                pid = tm_to_player.get(tm_id)
                if pid is not None and pid < 0 and row is not None:
                    moved_players.append({"pid": pid, "team": row.bzz_team_id})
                continue
            name = r.get("player_name") or ""
            age = int(r["current_age"]) if (r.get("current_age") or "").isdigit() else None
            match = None
            if row is not None and row.bzz_team_id and row.bzz_team_id > 0:
                cands = [
                    p for p in by_team.get(row.bzz_team_id, [])
                    if p.api_id not in taken and _names_compatible(name, p.name or "")
                    and (age is None or p.date_of_birth is None or abs(age_at(p.date_of_birth, today) - age) <= 1)
                ]
                match = cands[0] if len(cands) == 1 else None
            if match is None:
                cands = [
                    p for p in by_name.get(fold_accents(name), [])
                    if p.api_id not in taken and age is not None and p.date_of_birth is not None
                    and abs(age_at(p.date_of_birth, today) - age) <= 1
                    and country_iso(p.nationality) == country_iso(r.get("nationality"))
                ]
                match = cands[0] if len(cands) == 1 else None
            if match is not None:
                new_links.append({"player_api_id": match.api_id, "tm_id": tm_id, "source": "portal"})
                taken.add(match.api_id)
                tm_known.add(tm_id)
                report.portal_players_linked += 1
                continue
            team_id = row.bzz_team_id if row is not None else None
            new_players.append({
                "api_id": -tm_id, "internal_id": -tm_id, "name": name,
                "nationality": r.get("nationality") or None,
                "position": _POSITIONS.get((r.get("current_position") or "").lower()),
                "current_team_api_id": team_id,
                "jersey_number": int(r["shirt_number"]) if (r.get("shirt_number") or "").isdigit() else None,
            })
            new_links.append({"player_api_id": -tm_id, "tm_id": tm_id, "source": "portal"})
            tm_known.add(tm_id)
            report.portal_players_created += 1

    for i in range(0, len(new_players), 1000):
        chunk = new_players[i:i + 1000]
        ins = pg_insert(BzzPlayer).values(chunk)
        await session.execute(ins.on_conflict_do_update(
            index_elements=["api_id"],
            set_={k: ins.excluded[k] for k in ("name", "nationality", "position", "current_team_api_id", "jersey_number")},
        ))
    if moved_players:
        await session.execute(text(
            "UPDATE bzz_players SET current_team_api_id = :team "
            "WHERE api_id = :pid AND current_team_api_id IS DISTINCT FROM :team"
        ), moved_players)
    for i in range(0, len(new_links), 1000):
        chunk = new_links[i:i + 1000]
        await session.execute(text(
            "INSERT INTO player_tm_ids (player_api_id, tm_id, source) "
            "VALUES (:player_api_id, :tm_id, :source) ON CONFLICT (player_api_id) DO NOTHING"
        ), chunk)
    await session.commit()

    # 7. Réconciliation des clubs du portail, une fois tous les joueurs reliés.
    await _reconcile_portal_clubs(session, teams, portal_clubs, season, report)
    return report


def _other_league(iso: str) -> League:
    league_id = other_league_id(iso)
    return League(
        id=league_id, name="Autres clubs", country=COUNTRIES[iso][0], tier="9",
        kind="other", format="groups", expected_count=None, rank=league_id,
    )


def plan_portal_reconciliation(
    portal_clubs: dict[int, tuple[str, str | None, list[int], int]],
    rows_by_exact: dict[tuple[str | None, str], list[CanonicalTeam]],
    tm_to_player: dict[int, int],
    player_team: dict[int, int | None],
    by_bzz: dict[int, CanonicalTeam],
    *,
    min_votes: int = 5,
    lead: float = 1.5,
) -> dict[int, CanonicalTeam]:
    """Club canonique voulu pour chaque club TM du portail (hors registre).

    1. Nom complet identique dans le même pays (ligne Bzzoiro unique).
    2. Sinon vote net des joueurs reliés : au moins `min_votes`, majorité, et
       `lead` fois le second — Bzzoiro range parfois des joueurs d'un club
       sous un homonyme, un vote serré ne tranche rien.
    Une ligne n'est voulue que par un seul club TM.
    """
    wanted: dict[int, CanonicalTeam] = {}
    used: set[int] = set()
    for tm_club, (name, country, _, _) in sorted(portal_clubs.items()):
        exact = rows_by_exact.get((country_iso(country), fold_accents(name).strip().lower()), [])
        exact = [r for r in exact if r.bzz_team_id and r.bzz_team_id > 0]
        if len(exact) == 1 and id(exact[0]) not in used:
            wanted[tm_club] = exact[0]
            used.add(id(exact[0]))
    for tm_club, (_, _, members, _) in sorted(portal_clubs.items()):
        if tm_club in wanted:
            continue
        votes: Counter = Counter()
        known = 0
        for tm_id in members:
            pid = tm_to_player.get(tm_id)
            if pid is None:
                continue
            team = player_team.get(pid)
            if team in by_bzz and id(by_bzz[team]) in used:
                continue  # joueur déjà compté pour le club d'une autre ligne
            known += 1
            if team and team > 0 and team in by_bzz:
                votes[team] += 1
        ranked = votes.most_common(2)
        if not ranked:
            continue
        team, n = ranked[0]
        runner = ranked[1][1] if len(ranked) > 1 else 0
        if n >= min_votes and n / known >= 0.5 and n >= lead * runner:
            wanted[tm_club] = by_bzz[team]
            used.add(id(by_bzz[team]))
    return wanted


async def _reconcile_portal_clubs(
    session: AsyncSession,
    teams: "_Teams",
    portal_clubs: dict[int, tuple[str, str | None, list[int], int]],
    season: str,
    report: UniverseReport,
) -> None:
    if not portal_clubs:
        return
    tm_to_player = dict((await session.execute(text("SELECT tm_id, player_api_id FROM player_tm_ids"))).all())
    player_team = dict((await session.execute(select(BzzPlayer.api_id, BzzPlayer.current_team_api_id))).all())
    women = {lid for lid, m in LEAGUE_REGISTRY.items() if m.kind == KIND_WOMEN}
    rows_by_exact: dict[tuple[str | None, str], list[CanonicalTeam]] = defaultdict(list)
    for r in teams.rows:
        if r.league_api_id in women:
            continue
        for label in {r.name_en, r.name_fr}:
            if label:
                rows_by_exact[(country_iso(r.country), fold_accents(label).strip().lower())].append(r)
    by_bzz = {k: v for k, v in teams.by_bzz.items() if v.league_api_id not in women}
    wanted = plan_portal_reconciliation(portal_clubs, rows_by_exact, tm_to_player, player_team, by_bzz)

    # Seuls changent les clubs dont la ligne voulue est libre (sans TM, ou
    # avec un TM du portail lui-même réattribué) : jamais un club du registre.
    moves = {}
    for tm_club, row in wanted.items():
        holder = teams.by_tm.get(tm_club)
        if holder is row:
            continue
        if row.transfermarkt_club_id is not None and row.transfermarkt_club_id not in portal_clubs:
            continue
        moves[tm_club] = (holder, row)
    if not moves:
        return

    for tm_club, (holder, row) in moves.items():
        if holder is not None:
            holder.transfermarkt_club_id = None
        if row.transfermarkt_club_id is not None:
            teams.by_tm.pop(row.transfermarkt_club_id, None)
            row.transfermarkt_club_id = None
        teams.by_tm.pop(tm_club, None)
    await session.flush()

    other_needed: set[str] = set()
    for tm_club, (holder, row) in moves.items():
        _, country, _, league_id = portal_clubs[tm_club]
        row.transfermarkt_club_id = tm_club
        teams.by_tm[tm_club] = row
        if row.league_api_id is None or is_external_league(row.league_api_id):
            row.league_api_id = league_id
            row.season = season
        report.portal_clubs_reconciled += 1
        if holder is None or holder is row:
            continue
        has_fixtures = holder.id is not None and (await session.execute(text(
            "SELECT 1 FROM fixtures WHERE home_canonical_team_id = :i OR away_canonical_team_id = :i LIMIT 1"
        ), {"i": holder.id})).first() is not None
        if holder.bzz_team_id is not None and holder.bzz_team_id < 0 and not has_fixtures:
            # Doublon vide créé faute de correspondance : ses joueurs
            # rejoignent le vrai club, la ligne disparaît.
            await session.execute(
                update(BzzPlayer).where(BzzPlayer.current_team_api_id == holder.bzz_team_id)
                .values(current_team_api_id=row.bzz_team_id)
            )
            teams.by_bzz.pop(holder.bzz_team_id, None)
            teams.rows.remove(holder)
            await session.delete(holder)
            report.portal_duplicates_merged += 1
        elif holder.league_api_id == league_id and holder.transfermarkt_club_id is None:
            # Le club Bzzoiro mal relié quitte ce championnat pour les
            # « Autres clubs » de son pays.
            iso = country_iso(holder.country)
            holder.league_api_id = other_league_id(iso) if iso else None
            if iso:
                other_needed.add(iso)
    existing = set((await session.execute(
        select(League.id).where(League.id.in_([other_league_id(i) for i in other_needed]))
    )).scalars().all()) if other_needed else set()
    for iso in other_needed:
        if other_league_id(iso) not in existing:
            session.add(_other_league(iso))
    await session.commit()


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

def fetch_portal_rosters(http: httpx.Client) -> dict[str, list[dict[str, str]]]:
    """{code: lignes *_summary.csv} pour chaque championnat du portail."""
    codes = list_league_codes(http.get(PORTAL_INDEX_URL).raise_for_status().text)
    out: dict[str, list[dict[str, str]]] = {}
    for code in codes:
        try:
            raw = http.get(f"{PORTAL_DATA_URL}/{code}_summary.csv").raise_for_status().text
        except httpx.HTTPError as exc:
            logger.warning("Univers Atlas : effectif portail %s illisible (%s).", code, exc)
            continue
        out[code] = list(csv.DictReader(io.StringIO(raw)))
    return out


# Champs lus par `build_player_values` et `build_directories` : on ne garde
# que ceux-là (240 000 fiches en mémoire). Noms de la v2 (/api/v2/players/).
_BZZ_FIELDS = (
    "id", "name", "short_name", "date_of_birth", "nationality", "position",
    "height_cm", "jersey_number", "market_value_eur", "current_team", "national_team",
    "current_team_id", "national_team_id",
)


async def _pages_v2(client: Any, path: str) -> AsyncIterator[list[dict[str, Any]]]:
    """Parcourt une liste v2 page par page (200 lignes, lien `next`)."""
    from urllib.parse import urlparse

    url: str | None = path
    params: dict[str, Any] | None = {"limit": 200}
    while url:
        data = await client.get_page(url, params)
        yield data.get("results") or []
        nxt = data.get("next")
        if not nxt:
            return
        parsed = urlparse(nxt)
        url, params = f"{parsed.path}?{parsed.query}", None


async def fetch_all_bzz_players(client: Any) -> list[dict[str, Any]]:
    """Toutes les fiches joueurs Bzzoiro (~1 200 pages de 200).

    Depuis la v2 (04/12/2026), le club et la sélection d'une fiche
    (`current_team`, `national_team`) n'ont plus de pays. `build_directories`
    s'en sert pour rapprocher et créer les clubs : on le recopie depuis
    l'annuaire des équipes (/api/v2/teams/, ~50 pages).
    """
    pays: dict[int, str] = {}
    async for page in _pages_v2(client, "/api/v2/teams/"):
        for t in page:
            if t.get("id") and t.get("country"):
                pays[t["id"]] = t["country"]

    rows: list[dict[str, Any]] = []
    async for page in _pages_v2(client, "/api/v2/players/"):
        for r in page:
            row = {k: r.get(k) for k in _BZZ_FIELDS}
            for cle in ("current_team", "national_team"):
                equipe = row.get(cle)
                if isinstance(equipe, dict) and equipe.get("id") and not equipe.get("country"):
                    row[cle] = {**equipe, "country": pays.get(equipe["id"])}
            rows.append(row)
    return rows
