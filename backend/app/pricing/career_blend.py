"""Beta pricing — rythme de référence mélangé (buteur / passeur).

Mélange, saison par saison, le meilleur estimateur disponible :
    - saisons couvertes par Bzzoiro (bzz_player_season_stats) -> xG/xA
      (xg_per_90 / xa_per_90, agrégés TOUTES compétitions) ;
    - saisons plus anciennes (hors couverture Bzzoiro) -> buts/passes réels
      depuis la carrière (player_career_seasons, brique 1), agrégés TOUTES
      compétitions.

Une saison couverte par Bzzoiro ne doit JAMAIS être reprise depuis
player_career_seasons (anti-double-comptage) : Bzzoiro (xG) prime, la
carrière ne comble que les saisons antérieures à cette couverture.

Formule (validée) :
    rythme = Σ_s [minutes_s * decay^age_s * taux_s] / Σ_s [minutes_s * decay^age_s]

avec age_s = (année de début de la saison courante) - (année de début de la
saison s), et decay = BLEND_DECAY. Les saisons avec < 90 minutes jouées sont
ignorées (bruit statistique).

team_xg.py (moteur Alpha, gelé) n'est pas touché par ce module.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.bzzoiro.league_registry import FRIENDLY_LEAGUE_IDS
from app.models.bzzoiro import BzzPlayerSeasonStat
from app.models.player_career import PlayerCareerSeason
from app.services.season_service import current_season, season_start

logger = logging.getLogger(__name__)

BLEND_DECAY = 0.50  # buteur ; ajustable, calibré plus tard
# Passeur : chaque saison pèse 70 % de la suivante. Calibré le 27/11/2026 hors
# échantillon (894 joueurs, prédiction faite sans la saison en cours, réglage
# choisi sur une moitié et vérifié sur l'autre) : 0.70 bat 0.30 / 0.50 / 0.85 / 1.0.
ASSIST_BLEND_DECAY = 0.70
# Part du xA dans le taux passeur d'une saison Bzzoiro ; le reste = passes
# décisives réellement données. Le xA voit mal les passes d'un avant-centre
# (remises, ballons déviés) : moitié-moitié prédit mieux que le xA seul.
ASSIST_XA_WEIGHT = 0.50
MIN_SEASON_MINUTES = 90  # en dessous, la saison est ignorée (bruit)


@dataclass(frozen=True)
class BlendedRhythm:
    """Rythme de référence mélangé (Beta) pour un joueur."""

    goal_rate_per_90: float
    assist_rate_per_90: float
    seasons_used: int
    has_career: bool
    # Taille d'échantillon (matchs de 90 min, pondérés par l'ancienneté) :
    # dit quelle confiance accorder au rythme avant de le ramener vers le poste.
    goal_n90: float | None = None
    assist_n90: float | None = None
    # Buteur hors dernière saison Bzzoiro : ce que le joueur avait montré AVANT
    # la saison lue par Alpha. n90 = 0 -> aucun passé connu.
    passe_goal_rate: float | None = None
    passe_goal_n90: float | None = None


def _echantillon(entries: list[tuple[int, float, float]], decay: float) -> float:
    return sum(m * decay**age for age, m, _ in entries if m >= MIN_SEASON_MINUTES) / 90.0


def _tailles(
    entries_goal: list[tuple[int, float, float]],
    entries_assist: list[tuple[int, float, float]],
    annee_courante: int,
    annee_alpha: int | None,
) -> dict[str, float | None]:
    """Échantillons du mélange, et rythme buteur sans la saison lue par Alpha."""
    age_alpha = None if annee_alpha is None else annee_courante - annee_alpha
    passe = [e for e in entries_goal if e[0] != age_alpha]
    return {
        "goal_n90": _echantillon(entries_goal, BLEND_DECAY),
        "assist_n90": _echantillon(entries_assist, ASSIST_BLEND_DECAY),
        "passe_goal_rate": blend_rate(passe),
        "passe_goal_n90": _echantillon(passe, BLEND_DECAY),
    }


def blend_rate(
    entries: list[tuple[int, float, float]], decay: float = BLEND_DECAY
) -> float | None:
    """Moyenne pondérée par ancienneté : Σ[minutes*decay^age*taux] / Σ[minutes*decay^age].

    entries: liste de (age_s, minutes_s, taux_s). Les saisons avec
    minutes_s < MIN_SEASON_MINUTES sont ignorées. Retourne None si aucune
    saison valide.
    """
    numerator = 0.0
    denominator = 0.0
    for age, minutes, rate in entries:
        if minutes < MIN_SEASON_MINUTES:
            continue
        weight = minutes * (decay**age)
        numerator += weight * rate
        denominator += weight
    if denominator <= 0:
        return None
    return numerator / denominator


def _minutes_mesurees(minutes: float, minutes_xg: float | None) -> float:
    """Temps de jeu des matchs où le xG est mesuré ; NULL (pas encore calculé)
    -> tout le temps de jeu, l'ancien comportement."""
    return minutes if minutes_xg is None else minutes_xg


def _taux_but_bzz(xg: float, buts: float, minutes: float, buts_mesures: float | None = None) -> float:
    """Taux buteur par 90 d'une saison Bzzoiro : production sur TOUTE la
    saison = xG des matchs mesurés + vrais buts des matchs non mesurés.
    Saison toute mesurée -> xG seul ; rien de mesuré (championnat non couvert,
    saison 2021-22) -> vrais buts seuls."""
    hors = max(0.0, buts - (buts if buts_mesures is None else buts_mesures))
    return (xg + hors) / (minutes / 90.0)


def _taux_passe_bzz(
    xa: float, passes: float, minutes: float, passes_mesurees: float | None = None,
) -> float:
    """Taux passeur par 90 d'une saison Bzzoiro : moitié « xA des matchs
    mesurés + vraies passes des autres », moitié vraies passes."""
    hors = max(0.0, passes - (passes if passes_mesurees is None else passes_mesurees))
    taux_passes = passes / (minutes / 90.0)
    return ASSIST_XA_WEIGHT * (xa + hors) / (minutes / 90.0) + (1 - ASSIST_XA_WEIGHT) * taux_passes


def _season_start_year(season: str) -> int | None:
    """Année de début d'une saison "NNNN-NNNN", ou None si format invalide."""
    try:
        return season_start(season).year
    except ValueError:
        logger.warning("bzz_player_season_stats.season au format invalide, ignoré: %r", season)
        return None


async def blended_rhythms_for(
    session: AsyncSession, player_api_ids: list[int]
) -> dict[int, BlendedRhythm]:
    """Rythmes mélangés de PLUSIEURS joueurs, en deux requêtes au total.

    Même résultat que `blended_rhythm` appelé joueur par joueur -- verrouillé
    par `test_lot_identique_a_lunitaire`. La version par lot existe parce que
    le pricing en a besoin pour une cinquantaine de joueurs à chaque match,
    dans une boucle qui tourne toutes les 60 secondes : cinquante allers-
    retours en base y seraient trop coûteux.

    Les joueurs sans aucune saison exploitable sont absents du dictionnaire
    rendu -- l'appelant retombe alors sur l'a priori de poste.
    """
    if not player_api_ids:
        return {}

    season_str = await current_season(session)
    current_year = season_start(season_str).year
    ids = list(set(player_api_ids))

    # Requête 1 — bzz, agrégé par (joueur, saison), toutes compétitions.
    bzz_rows = (await session.execute(
        select(
            BzzPlayerSeasonStat.player_api_id,
            BzzPlayerSeasonStat.season,
            BzzPlayerSeasonStat.minutes_played,
            BzzPlayerSeasonStat.expected_goals,
            BzzPlayerSeasonStat.expected_assists,
            BzzPlayerSeasonStat.goal_assist,
            BzzPlayerSeasonStat.goals,
            BzzPlayerSeasonStat.minutes_xg,
            BzzPlayerSeasonStat.goals_xg,
            BzzPlayerSeasonStat.assists_xg,
        ).where(
            BzzPlayerSeasonStat.player_api_id.in_(ids),
            # Amicaux exclus : enjeu nul, ils fausseraient les taux par 90.
            or_(
                BzzPlayerSeasonStat.league_api_id.is_(None),
                BzzPlayerSeasonStat.league_api_id.not_in(FRIENDLY_LEAGUE_IDS),
            ),
        )
    )).all()

    bzz: dict[int, dict[str, dict[str, float]]] = {}
    for pid, season, minutes, xg, xa, ast, buts, m_xg, b_xg, a_xg in bzz_rows:
        if season is None:
            continue
        bucket = bzz.setdefault(pid, {}).setdefault(
            season, {"minutes": 0.0, "xg": 0.0, "xa": 0.0, "ast": 0.0, "buts": 0.0, "m_xg": 0.0}
        )
        bucket["buts"] += buts or 0
        bucket["m_xg"] += _minutes_mesurees(minutes or 0, m_xg)
        # Buts / passes des matchs mesurés ; colonne pas encore calculée -> tout.
        bucket["b_xg"] = bucket.get("b_xg", 0.0) + ((buts or 0) if m_xg is None or b_xg is None else b_xg)
        bucket["a_xg"] = bucket.get("a_xg", 0.0) + ((ast or 0) if m_xg is None or a_xg is None else a_xg)
        bucket["minutes"] += minutes or 0
        bucket["xg"] += xg or 0.0
        bucket["xa"] += xa or 0.0
        bucket["ast"] += ast or 0

    # Requête 2 — carrière, agrégée par (joueur, année de début de saison).
    career_rows = (await session.execute(
        select(
            PlayerCareerSeason.player_api_id,
            PlayerCareerSeason.season_start_year,
            PlayerCareerSeason.goals,
            PlayerCareerSeason.assists,
            PlayerCareerSeason.minutes,
        ).where(PlayerCareerSeason.player_api_id.in_(ids))
    )).all()

    career: dict[int, dict[int, dict[str, float]]] = {}
    for pid, year, goals, assists, minutes in career_rows:
        if year is None:
            continue
        bucket = career.setdefault(pid, {}).setdefault(
            year, {"minutes": 0.0, "goals": 0.0, "assists": 0.0}
        )
        bucket["minutes"] += minutes or 0
        bucket["goals"] += goals or 0
        bucket["assists"] += assists or 0

    out: dict[int, BlendedRhythm] = {}
    for pid in ids:
        par_saison = bzz.get(pid, {})
        # Anti-double-comptage : une année vue côté bzz n'est jamais reprise
        # depuis la carrière, même si bzz l'écarte faute de minutes. Sinon la
        # même saison compterait deux fois, en xG puis en buts réels.
        couvertes = {
            y for y in (_season_start_year(s) for s in par_saison) if y is not None
        }
        par_annee = {
            y: b for y, b in career.get(pid, {}).items() if y not in couvertes
        }

        entries_goal: list[tuple[int, float, float]] = []
        entries_assist: list[tuple[int, float, float]] = []
        for season, b in par_saison.items():
            year = _season_start_year(season)
            if year is None or b["minutes"] < MIN_SEASON_MINUTES:
                continue
            age = current_year - year
            entries_goal.append((age, b["minutes"], _taux_but_bzz(b["xg"], b["buts"], b["minutes"], b["b_xg"])))
            entries_assist.append((age, b["minutes"], _taux_passe_bzz(b["xa"], b["ast"], b["minutes"], b["a_xg"])))

        n_carriere = 0
        for year, b in par_annee.items():
            if b["minutes"] < MIN_SEASON_MINUTES:
                continue
            age = current_year - year
            entries_goal.append((age, b["minutes"], b["goals"] / (b["minutes"] / 90.0)))
            entries_assist.append((age, b["minutes"], b["assists"] / (b["minutes"] / 90.0)))
            n_carriere += 1

        taux_goal = blend_rate(entries_goal)
        taux_assist = blend_rate(entries_assist, ASSIST_BLEND_DECAY)
        if taux_goal is None or taux_assist is None:
            continue
        out[pid] = BlendedRhythm(
            goal_rate_per_90=taux_goal,
            assist_rate_per_90=taux_assist,
            seasons_used=len(entries_goal),
            has_career=n_carriere > 0,
            **_tailles(entries_goal, entries_assist, current_year, max(couvertes, default=None)),
        )
    return out


async def blended_rhythm(session: AsyncSession, player_api_id: int) -> BlendedRhythm | None:
    """Rythme mélangé (buteur + passeur) d'un joueur, ou None si aucune donnée."""
    season_str = await current_season(session)
    current_year = season_start(season_str).year

    bzz_result = await session.execute(
        select(
            BzzPlayerSeasonStat.season,
            BzzPlayerSeasonStat.minutes_played,
            BzzPlayerSeasonStat.expected_goals,
            BzzPlayerSeasonStat.expected_assists,
            BzzPlayerSeasonStat.goal_assist,
            BzzPlayerSeasonStat.goals,
            BzzPlayerSeasonStat.minutes_xg,
            BzzPlayerSeasonStat.goals_xg,
            BzzPlayerSeasonStat.assists_xg,
        ).where(
            BzzPlayerSeasonStat.player_api_id == player_api_id,
            or_(
                BzzPlayerSeasonStat.league_api_id.is_(None),
                BzzPlayerSeasonStat.league_api_id.not_in(FRIENDLY_LEAGUE_IDS),
            ),
        )
    )

    # Agrégation toutes compétitions confondues, par saison (une ligne bzz
    # par (joueur, ligue, saison) -> plusieurs lignes possibles par saison).
    bzz_by_season: dict[str, dict[str, float]] = {}
    for season, minutes, xg, xa, ast, buts, m_xg, b_xg, a_xg in bzz_result.all():
        if season is None:
            continue
        bucket = bzz_by_season.setdefault(
            season, {"minutes": 0.0, "xg": 0.0, "xa": 0.0, "ast": 0.0, "buts": 0.0, "m_xg": 0.0}
        )
        bucket["buts"] += buts or 0
        bucket["m_xg"] += _minutes_mesurees(minutes or 0, m_xg)
        # Buts / passes des matchs mesurés ; colonne pas encore calculée -> tout.
        bucket["b_xg"] = bucket.get("b_xg", 0.0) + ((buts or 0) if m_xg is None or b_xg is None else b_xg)
        bucket["a_xg"] = bucket.get("a_xg", 0.0) + ((ast or 0) if m_xg is None or a_xg is None else a_xg)
        bucket["minutes"] += minutes or 0
        bucket["xg"] += xg or 0.0
        bucket["xa"] += xa or 0.0
        bucket["ast"] += ast or 0

    goal_entries: list[tuple[int, float, float]] = []
    assist_entries: list[tuple[int, float, float]] = []
    bzz_covered_years: set[int] = set()

    for season, bucket in bzz_by_season.items():
        year = _season_start_year(season)
        if year is None:
            continue
        # La saison est "couverte" par bzz dès qu'une ligne existe, même si
        # elle sera écartée du mélange faute de minutes -> anti-double-
        # comptage : jamais reprise depuis la carrière.
        bzz_covered_years.add(year)

        minutes = bucket["minutes"]
        if minutes < MIN_SEASON_MINUTES:
            continue
        age = current_year - year
        goal_rate = _taux_but_bzz(bucket["xg"], bucket["buts"], minutes, bucket["b_xg"])
        assist_rate = _taux_passe_bzz(bucket["xa"], bucket["ast"], minutes, bucket["a_xg"])
        goal_entries.append((age, minutes, goal_rate))
        assist_entries.append((age, minutes, assist_rate))

    career_result = await session.execute(
        select(
            PlayerCareerSeason.season_start_year,
            PlayerCareerSeason.goals,
            PlayerCareerSeason.assists,
            PlayerCareerSeason.minutes,
        ).where(PlayerCareerSeason.player_api_id == player_api_id)
    )

    # Agrégation toutes compétitions confondues, par année de début de
    # saison — en excluant toute saison déjà couverte par bzz.
    career_by_year: dict[int, dict[str, float]] = {}
    for year, goals, assists, minutes in career_result.all():
        if year is None or year in bzz_covered_years:
            continue
        bucket = career_by_year.setdefault(year, {"minutes": 0.0, "goals": 0.0, "assists": 0.0})
        bucket["minutes"] += minutes or 0
        bucket["goals"] += goals or 0
        bucket["assists"] += assists or 0

    n_career_used = 0
    for year, bucket in career_by_year.items():
        minutes = bucket["minutes"]
        if minutes < MIN_SEASON_MINUTES:
            continue
        age = current_year - year
        goal_rate = bucket["goals"] / (minutes / 90.0)
        assist_rate = bucket["assists"] / (minutes / 90.0)
        goal_entries.append((age, minutes, goal_rate))
        assist_entries.append((age, minutes, assist_rate))
        n_career_used += 1

    blended_goal = blend_rate(goal_entries)
    blended_assist = blend_rate(assist_entries, ASSIST_BLEND_DECAY)

    if blended_goal is None or blended_assist is None:
        return None

    return BlendedRhythm(
        goal_rate_per_90=blended_goal,
        assist_rate_per_90=blended_assist,
        seasons_used=len(goal_entries),
        has_career=n_career_used > 0,
        **_tailles(goal_entries, assist_entries, current_year, max(bzz_covered_years, default=None)),
    )
