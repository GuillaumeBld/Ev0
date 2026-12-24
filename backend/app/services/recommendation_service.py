"""Recommendation generation service.

Combines pricing engine, odds data, and strategy to generate
actionable betting recommendations.
"""

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.alerts import alert_bg
from app.ingestion.scrape_result import AVEC_SUB, SANS_SUB
from app.models.match_odds import MatchOddsSnapshot
from app.models.recommendations import MarketType
from app.pricing.consensus_marche import observation_marche
from app.pricing.goalscorer import (
    calculate_edge,
    ev_anytime,
    devig_implied_prob,
    GOALSCORER_MARKET_MARGIN,
)
from app.pricing.team_xg import load_match_pricing
from app.services.market_xg import p_poisson_away_win, p_poisson_draw, p_poisson_home_win
from app.services.player_identity import SquadPlayer, resolve_odds_player
from app.services.recommendations_service import build_recommendations_for_player
from app.strategy.selector import RecommendationFilter, select_bets

logger = logging.getLogger(__name__)

# Une cote plus vieille que ça n'est plus considérée jouable (marché suspendu,
# ligne bougée, scraper arrêté) — elle n'entre plus dans le calcul d'edge.
_ODDS_MAX_AGE_HOURS = 24

# Une value déjà signalée ne resonne que si le marché dépasse de 5 % la cote
# sur laquelle l'utilisateur a été alerté. Évite le flood : le scraping
# réévalue toutes les recos toutes les 60 secondes.
ALERT_RISE_RATIO = 1.05

# Au-delà de cette part de cotes joueur non reliées à un joueur Atlas sur un
# match, une alerte « incidents » liste les noms : ces cotes ne produisent
# aucune reco, il faut le voir.
UNRESOLVED_ODDS_ALERT_RATIO = 0.10


# Dernier lot de noms non reliés signalé par match : on ne réalerte que
# quand ce lot change (les compteurs n'entrent pas dans la clé). Mémoire du
# process — un redémarrage du worker réémet au plus une alerte par match.
_unresolved_alerted: dict[int, frozenset[str]] = {}


def alert_unresolved_odds(
    fixture_id: int, fixture_label: str, total: int, unresolved: int, names: set[str],
) -> bool:
    """Alerte `incidents` si plus de 10 % des cotes du match sont non reliées.

    Une seule alerte par (match, lot de noms) : le scraping repasse toutes les
    60 s, l'alerte ne repart que si de nouveaux noms apparaissent ou changent.
    Appelée uniquement par le worker (process_scraped_fixtures).
    """
    if total <= 0 or unresolved <= 0 or unresolved / total <= UNRESOLVED_ODDS_ALERT_RATIO:
        return False
    key = frozenset(names)
    if _unresolved_alerted.get(fixture_id) == key:
        return False
    _unresolved_alerted[fixture_id] = key
    alert_bg(
        f"Cotes joueurs non reliées à l'Atlas — {fixture_label} : "
        f"{unresolved}/{total} ({unresolved / total:.0%}), aucune reco pour : "
        f"{', '.join(sorted(names))}",
        "incidents",
    )
    return True


def _noter_marche(rec, obs: dict | None) -> None:
    """Remplace l'observation du marché d'une reco (nouveau dict : la colonne
    JSON n'est réécrite que si l'objet change)."""
    if obs is None:
        return
    explication = dict(rec.explanation or {})
    if explication.get("marche") == obs:
        return
    explication["marche"] = obs
    rec.explanation = explication


def should_alert(alerted_odds: float | None, market_odds: float) -> bool:
    """True si `market_odds` constitue un nouveau plus haut notifiable."""
    if alerted_odds is None:
        return True
    return market_odds >= alerted_odds * ALERT_RISE_RATIO


# Position-based xG/xA defaults for players with stats in DB but missing per-90 values
POSITION_DEFAULTS: dict[str, dict[str, float]] = {
    "FW": {"xg_per_90": 0.35, "xa_per_90": 0.15},
    "MF": {"xg_per_90": 0.10, "xa_per_90": 0.12},
    "DF": {"xg_per_90": 0.03, "xa_per_90": 0.03},
    "GK": {"xg_per_90": 0.00, "xa_per_90": 0.00},
}
DEFAULT_POSITION_FALLBACK = {"xg_per_90": 0.10, "xa_per_90": 0.08}  # Unknown position

# Bzzoiro single-char position → canonical FW/MF/DF/GK
_BZZ_POSITION_MAP: dict[str, str] = {"G": "GK", "D": "DF", "M": "MF", "F": "FW"}


def _normalize_position(raw_position: str | None) -> str | None:
    """Map various position formats to canonical FW/MF/DF/GK.

    Handles Bzzoiro single-char (G/D/M/F) and legacy multi-char formats."""
    if not raw_position:
        return None
    pos = raw_position.strip().upper()
    # Direct match for standard codes
    if pos in POSITION_DEFAULTS:
        return pos
    # Bzzoiro single-char (G/D/M/F)
    if pos in _BZZ_POSITION_MAP:
        return _BZZ_POSITION_MAP[pos]
    # Legacy multi-char fallbacks
    if "GK" in pos:
        return "GK"
    if pos.startswith("F") or "FW" in pos:
        return "FW"
    if pos.startswith("D") or "DF" in pos or "CB" in pos:
        return "DF"
    if pos.startswith("M") or "MF" in pos or "AM" in pos:
        return "MF"
    return None


async def generate_recommendations(
    fixtures: list[dict[str, Any]],
    odds_data: dict[str, list[dict[str, Any]]],
    db: AsyncSession,
    db_fixtures: list,           # objets Fixture ORM
    filter_config: RecommendationFilter | None = None,
    pen_takers: dict[str, tuple[int | None, int | None]] | None = None,
) -> list[dict[str, Any]]:
    """Generate betting recommendations for upcoming fixtures.

    Delegates all pricing to load_match_pricing (top-down engine).
    Fixtures without market xG data are skipped.
    """
    all_recommendations = []
    _matched = 0
    _unmatched = 0
    _unresolved = 0
    _skipped_position = 0
    _skipped_no_signal = 0

    # Index ORM objects par external_id
    fixture_orm_map = {str(f.external_id): f for f in db_fixtures}

    for fixture in fixtures:
        fixture_id = str(fixture.get("fixture_id") or fixture.get("id") or "")
        home_team = str(fixture.get("home_team") or "")
        away_team = str(fixture.get("away_team") or "")
        kickoff = fixture.get("kickoff_utc")
        league = fixture.get("league")

        fixture_orm = fixture_orm_map.get(fixture_id)
        if not fixture_orm:
            continue

        # Pen taker overrides
        pen_home_id, pen_away_id = (pen_takers or {}).get(fixture_id, (None, None))

        # Get pricing from the single top-down engine
        pricing = await load_match_pricing(
            db, fixture_orm,
            home_pen_taker_override=pen_home_id,
            away_pen_taker_override=pen_away_id,
        )
        if pricing is None:
            logger.warning("rec_service: no market xG for fixture %s — skipping", fixture_id)
            continue

        xg_source = pricing.xg_source
        home_match_xg = pricing.home_match_xg
        away_match_xg = pricing.away_match_xg

        # Cote ↔ allocation par identifiant Atlas (allocation.player_id ==
        # bzz_players.api_id == player_odds_snapshots.player_api_id).
        alloc_by_id: dict[int, Any] = {
            alloc.player_id: alloc for alloc in pricing.home_players + pricing.away_players
        }

        fixture_odds = odds_data.get(fixture_id, [])
        _fx_unresolved: set[str] = set()
        _fx_unresolved_count = 0
        for odds_entry in fixture_odds:
            player_name = odds_entry.get("player_name")
            player_api_id = odds_entry.get("player_api_id")
            market_type = odds_entry.get("market_type", "goalscorer")
            market_odds = odds_entry.get("odds", 0)
            bookmaker = odds_entry.get("bookmaker", "unknown")
            avec_sub = odds_entry.get("variant") == AVEC_SUB

            if not player_name or market_odds <= 1:
                continue

            if player_api_id is None:
                _unresolved += 1
                _fx_unresolved_count += 1
                _fx_unresolved.add(player_name)
                continue

            alloc = alloc_by_id.get(player_api_id)
            if not alloc:
                _unmatched += 1
                continue

            if alloc.position == "GK":
                _skipped_position += 1
                continue

            _matched += 1

            # Cote Ev0 de la MÊME variante que la cote du book : une cote
            # « ou son remplaçant » se juge contre notre cote avec sub, une
            # cote sans sub contre notre cote sans sub.
            if market_type == "goalscorer":
                fair_odds = alloc.fair_odds_goal_supersub if avec_sub else alloc.fair_odds_goal
                probability = alloc.p_goal_supersub if avec_sub else alloc.prob_goal
                lambda_val = alloc.lambda_total
                has_form = alloc.has_form_goal
            else:
                fair_odds = alloc.fair_odds_assist_supersub if avec_sub else alloc.fair_odds_assist
                probability = alloc.p_assist_supersub if avec_sub else alloc.prob_assist
                lambda_val = alloc.lambda_assist
                has_form = alloc.has_form_assist

            # Pas de matiere, pas de prix : allocate_player rend 0 quand la part
            # du xG d'equipe est nulle. Sans cette garde le joueur ressortait en
            # NO_VALUE avec un edge de 0 — une ligne qui n'aurait jamais du
            # exister, et un echec silencieux.
            if not fair_odds or probability <= 0:
                _skipped_no_signal += 1
                continue

            edge = calculate_edge(fair_odds, market_odds)
            ev = round(ev_anytime(probability, market_odds), 4)
            market_devigged_prob = round(devig_implied_prob(market_odds, GOALSCORER_MARKET_MARGIN), 4)

            # Confidence
            matches = alloc.matches_played
            if matches >= 10 and has_form:
                confidence = 0.85
            elif matches >= 5:
                confidence = 0.70
            elif matches >= 3:
                confidence = 0.55
            elif matches >= 1:
                confidence = 0.40
            else:
                confidence = 0.25

            if edge >= 0.05:
                classification = "VALUE"
            elif edge >= 0.0:
                classification = "NO_VALUE"
            else:
                classification = "AVOID"

            team_lambda = home_match_xg if alloc.team == home_team else away_match_xg

            recommendation = {
                "fixture_id": fixture_id,
                "fixture_name": f"{home_team} vs {away_team}",
                "kickoff_utc": kickoff,
                "league": league,
                "player_name": alloc.player_name,
                "player_id": alloc.player_id,
                "bookmaker_player_name": player_name,
                "team": alloc.team,
                "market_type": market_type,
                "variant": AVEC_SUB if avec_sub else SANS_SUB,
                "fair_probability": round(probability, 4),
                "fair_odds": fair_odds,
                "lambda_intensity": round(lambda_val, 4),
                "market_odds": market_odds,
                "best_bookmaker": bookmaker,
                "edge": edge,
                "ev_anytime": ev,
                "market_devigged_prob": market_devigged_prob,
                "classification": classification,
                "confidence": confidence,
                "xg_source": xg_source,
                "is_pen_taker": alloc.is_pen_taker,
                "explanation": {
                    "model": "top_down_v2",
                    "xg_source": xg_source,
                    "team": alloc.team,
                    "team_lambda": round(team_lambda, 3),
                    "expected_minutes": alloc.expected_minutes,
                    "lambda": round(lambda_val, 4),
                    "is_pen_taker": alloc.is_pen_taker,
                    "market_type": market_type,
                },
            }
            all_recommendations.append(recommendation)

        # Pas d'alerte ici (chemin API, à chaque affichage) : le worker
        # (process_scraped_fixtures) est la seule source de l'alerte.
        if _fx_unresolved_count:
            logger.warning(
                "rec_service: %s vs %s — %d cote(s) non reliée(s) à l'Atlas : %s",
                home_team, away_team, _fx_unresolved_count, sorted(_fx_unresolved),
            )

    logger.info(
        "Player matching: %d matched, %d non reliées Atlas, %d sans allocation, "
        "%d skipped (GK), %d skipped (sans signal)",
        _matched, _unresolved, _unmatched, _skipped_position, _skipped_no_signal,
    )

    selection = select_bets(all_recommendations, filter_config)
    return selection.selected


def _odds_rank(entry: dict[str, Any]) -> tuple[int, float]:
    """Préférence entre deux cotes du même joueur : avec sub d'abord, puis la plus haute."""
    return (1 if entry.get("variant") == AVEC_SUB else 0, entry["odds"])


def _one_odd_per_player(entries) -> list[dict[str, Any]]:
    """UNE cote par joueur et par marché, entre bookmakers.

    Ce chemin enregistre une reco par joueur x marché. La cote avec sub passe
    d'abord, quel que soit son niveau : une cote sans sub (plus haute) ne la
    masque jamais et ne sert que si aucun book ne propose le pari avec
    remplaçant. À variante égale, la meilleure cote.

    Regroupé par joueur Atlas (les graphies diffèrent d'un bookmaker à
    l'autre) ; une cote non reliée reste seule, sous son nom.
    """
    best: dict[tuple, dict[str, Any]] = {}
    for entry in entries:
        who = (
            ("id", entry["player_api_id"]) if entry["player_api_id"] is not None
            else ("nom", entry["player_name"], entry["bookmaker"])
        )
        key = (who, entry["market_type"])
        existing = best.get(key)
        if existing is None or _odds_rank(entry) > _odds_rank(existing):
            best[key] = entry
    return list(best.values())


async def get_recommendations_for_date(
    target_date: datetime,
    db: AsyncSession,
    filter_config: RecommendationFilter | None = None,
) -> tuple[list[dict[str, Any]], dict]:
    """
    Get recommendations for a specific date.

    Reads fixtures and odds from the DB (populated by the worker).

    Returns (recommendations, metadata) tuple.
    """
    from datetime import timedelta

    from app.models.fixtures import Fixture
    from app.models.player_odds_snapshot import PlayerOddsSnapshot as OddsSnapshotModel

    # 1. Load upcoming fixtures from DB (next 7 days from target_date)
    window_start = target_date
    window_end = target_date + timedelta(days=7)

    fixture_result = await db.execute(
        select(Fixture)
        .where(Fixture.status == "scheduled")
        .where(Fixture.kickoff_utc >= window_start)
        .where(Fixture.kickoff_utc <= window_end)
        .order_by(Fixture.kickoff_utc)
    )
    db_fixtures = list(fixture_result.scalars().all())

    fixtures: list[dict[str, Any]] = []
    odds_data: dict[str, list[dict[str, Any]]] = {}

    for f in db_fixtures:
        fixture_id = f.external_id
        fixtures.append(
            {
                "fixture_id": fixture_id,
                "home_team": f.home_team,
                "away_team": f.away_team,
                "kickoff_utc": str(f.kickoff_utc),
                "league": f.league,
            }
        )

        # Load odds from DB for this fixture — uniquement le DERNIER snapshot
        # par (joueur, marché, bookmaker) et pas plus vieux que 24h. Prendre le
        # max sur tout l'historique fabriquait de faux edges : une vieille cote
        # gonflée (ligne bougée, marché suspendu, scraper mort) gagnait le
        # "best odds" alors qu'elle n'est plus jouable.
        odds_cutoff = datetime.now(UTC) - timedelta(hours=_ODDS_MAX_AGE_HOURS)
        odds_result = await db.execute(
            select(OddsSnapshotModel)
            .where(
                OddsSnapshotModel.fixture_id == f.id,
                OddsSnapshotModel.scraped_at >= odds_cutoff,
            )
            .order_by(OddsSnapshotModel.scraped_at.desc())
        )
        # 1er passage (trié du plus récent au plus ancien) = dernier snapshot par book
        latest_per_book: dict[tuple[str, str, str], dict[str, Any]] = {}
        for o in odds_rows:
            bk_key = (o.player_name, o.market_type, o.bookmaker)
            if bk_key not in latest_per_book:
                latest_per_book[bk_key] = {
                    "player_name": o.player_name,
                    "player_api_id": o.player_api_id,
                    "market_type": o.market_type,
                    "variant": o.variant,
                    "odds": o.odds,
                    "bookmaker": o.bookmaker,
                }
        odds_data[fixture_id] = _one_odd_per_player(latest_per_book.values())

    if not fixtures:
        return [], {
            "fixtures_count": 0,
            "odds_data_keys": list(odds_data.keys()),
            "stage": "no_fixtures_for_date",
        }

    # 2. Load pen taker overrides from app_config
    from app.models.app_config import AppConfig
    pen_takers_by_fixture: dict[str, tuple[int | None, int | None]] = {}
    if db_fixtures:
        config_keys = [f"pen_taker::{f.id}" for f in db_fixtures]
        cfg_result = await db.execute(
            select(AppConfig).where(AppConfig.key.in_(config_keys))
        )
        for cfg in cfg_result.scalars().all():
            fid_str = cfg.key.split("::")[-1]
            try:
                import json as _json
                data = _json.loads(cfg.value)
                # Map fixture.id → external_id for lookup in generate_recommendations
                for f in db_fixtures:
                    if str(f.id) == fid_str:
                        pen_takers_by_fixture[f.external_id] = (data.get("home"), data.get("away"))
                        break
            except Exception:
                pass

    # 3. Generate recommendations (pricing delegated to load_match_pricing per fixture)
    recs = await generate_recommendations(
        fixtures,
        odds_data,
        db=db,
        db_fixtures=db_fixtures,
        filter_config=filter_config,
        pen_takers=pen_takers_by_fixture,
    )

    # 4. Add unique IDs
    for rec in recs:
        rec["id"] = str(uuid.uuid4())

    metadata = {
        "fixtures_count": len(fixtures),
        "player_stats_count": 0,  # now computed inside load_match_pricing per fixture
        "total_odds_entries": sum(len(v) for v in odds_data.values()),
        "recommendations_count": len(recs),
    }
    return recs, metadata


FR_H2H_BOOKMAKERS = ["betclic", "unibet", "pmu"]


async def _generate_h2h_recs(
    fixture_id: int,
    lh: float,
    la: float,
    session: AsyncSession,
    home_team: str = "home",
    away_team: str = "away",
) -> list[dict]:
    """Compute h2h recommendations for a single fixture.

    Returns a list of dicts (one per outcome with edge >= 0), each containing:
      outcome, display_name, fair_prob, fair_odds, lambda_intensity,
      best_bookmaker, best_odds, edge, classification
    """
    p_home = p_poisson_home_win(lh, la)
    p_draw = p_poisson_draw(lh, la)
    p_away = p_poisson_away_win(lh, la)

    outcomes = {
        "home": (p_home, lh, home_team),
        "draw": (p_draw, (lh + la) / 2, "Nul"),
        "away": (p_away, la, away_team),
    }

    snap_result = await session.execute(
        select(MatchOddsSnapshot).where(
            MatchOddsSnapshot.fixture_id == fixture_id,
            MatchOddsSnapshot.market_type == "h2h",
            MatchOddsSnapshot.bookmaker.in_(FR_H2H_BOOKMAKERS),
        ).order_by(MatchOddsSnapshot.snapshot_utc.desc())
    )
    snapshots = list(snap_result.scalars().all())

    # Keep only the most recent snapshot per (bookmaker, outcome), then take best odds across bookmakers
    latest_by_bookie_outcome: dict[tuple, dict] = {}
    for snap in snapshots:
        key = (snap.bookmaker, snap.outcome)
        if key not in latest_by_bookie_outcome:
            latest_by_bookie_outcome[key] = {"bookmaker": snap.bookmaker, "odds": snap.odds}

    best_by_outcome: dict[str, dict] = {}
    for (bookmaker, outcome), entry in latest_by_bookie_outcome.items():
        existing = best_by_outcome.get(outcome)
        if existing is None or entry["odds"] > existing["odds"]:
            best_by_outcome[outcome] = entry

    recs: list[dict] = []
    for outcome, (fair_prob, lambda_intensity, display_name) in outcomes.items():
        if fair_prob <= 0:
            continue
        if outcome not in best_by_outcome:
            continue

        fair_odds = 1.0 / fair_prob
        market_entry = best_by_outcome[outcome]
        market_odds = market_entry["odds"]
        edge = calculate_edge(fair_odds, market_odds)

        classification = "VALUE" if edge >= 0.05 else "NO_VALUE"

        recs.append({
            "outcome": outcome,
            "display_name": display_name,
            "fair_prob": round(fair_prob, 4),
            "fair_odds": round(fair_odds, 4),
            "lambda_intensity": round(lambda_intensity, 4),
            "best_bookmaker": market_entry["bookmaker"],
            "best_odds": market_odds,
            "edge": round(edge, 4),
            "classification": classification,
        })

    return recs


async def process_scraped_fixtures(
    fixture_ids: list[int],
    session: AsyncSession,
    filter_config: RecommendationFilter | None = None,
) -> dict[str, int]:
    """Run the full recommendation pipeline for fixtures that were just scraped.

    Called after each scrape tick. For each fixture:
    - Computes fresh market xG via load_match_pricing
    - Compares fresh player_odds_snapshots vs fair odds
    - Creates new recommendations for newly-VALUE players
    - Resurrects expired recommendations when odds recover to EV+
    - Updates best_odds/edge on existing pending/approved recs
    - Expires pending/approved recs for players that are no longer EV+
    """
    from app.models.app_config import AppConfig
    from app.models.fixtures import Fixture
    from app.models.player_odds_snapshot import PlayerOddsSnapshot
    from app.models.recommendations import Recommendation

    if not fixture_ids:
        return {"created": 0, "updated": 0, "expired": 0, "resurrected": 0}

    now = datetime.now(UTC)
    stats: dict[str, int] = {"created": 0, "updated": 0, "expired": 0, "resurrected": 0}
    movements: list[dict] = []

    def _record_movement(kind: str, rec, fixture_orm, bet_type: str,
                         market_odds: float, bookmaker: str, edge: float,
                         previous_odds: float | None, previous_edge: float | None) -> None:
        movements.append({
            "kind": kind,
            "player": rec.player_name,
            "fixture": f"{fixture_orm.home_team} vs {fixture_orm.away_team}",
            "kickoff": fixture_orm.kickoff_utc.strftime("%H:%M"),
            "competition_api_id": fixture_orm.competition_api_id,
            "league": fixture_orm.league,
            "bet_type": bet_type,
            "sans_sub": rec.market_type == MarketType.STANDARD,
            "odds": market_odds,
            "previous_odds": previous_odds,
            "bookmaker": bookmaker,
            "edge": edge,
            "previous_edge": previous_edge,
        })
        rec.alerted_odds = market_odds

    # Load fixture ORM objects
    fx_result = await session.execute(
        select(Fixture).where(Fixture.id.in_(fixture_ids))
    )
    fixtures = list(fx_result.scalars().all())
    if not fixtures:
        return stats

    # Load all existing recommendations for these fixtures (all statuses)
    rec_result = await session.execute(
        select(Recommendation).where(Recommendation.fixture_id.in_(fixture_ids))
    )
    all_recs = list(rec_result.scalars().all())
    rec_by_key: dict[tuple, Recommendation] = {
        (r.fixture_id, r.player_name, r.market_type, getattr(r, "bet_type", "goal")): r
        for r in all_recs
    }

    # Load pen taker overrides
    config_keys = [f"pen_taker::{f.id}" for f in fixtures]
    cfg_result = await session.execute(
        select(AppConfig).where(AppConfig.key.in_(config_keys))
    )
    pen_takers_by_fixture: dict[int, tuple[int | None, int | None]] = {}
    for cfg in cfg_result.scalars().all():
        fid_str = cfg.key.split("::")[-1]
        try:
            data = json.loads(cfg.value)
            pen_takers_by_fixture[int(fid_str)] = (data.get("home"), data.get("away"))
        except Exception:
            pass

    min_edge = filter_config.min_edge if filter_config else 0.05
    min_odds = filter_config.min_odds if filter_config else 1.3
    max_odds = filter_config.max_odds if filter_config else 15.0

    for fixture_orm in fixtures:
        pen_home, pen_away = pen_takers_by_fixture.get(fixture_orm.id, (None, None))

        # Cotes joueur du match, lues AVANT le calcul : un match qu'aucun book
        # ne cote (ni joueur, ni 1N2) ne peut produire aucune reco, on ne le
        # calcule pas. Avec tout l'Atlas au calendrier (700 matchs sur 10
        # jours), un tiers des matchs est dans ce cas.
        odds_rows = (await session.execute(
            select(PlayerOddsSnapshot).where(
                PlayerOddsSnapshot.fixture_id == fixture_orm.id
            )
        )).scalars().all()
        if not odds_rows:
            has_book_h2h = (await session.execute(
                select(MatchOddsSnapshot.id).where(
                    MatchOddsSnapshot.fixture_id == fixture_orm.id,
                    MatchOddsSnapshot.bookmaker.in_(FR_H2H_BOOKMAKERS),
                ).limit(1)
            )).scalars().all()
            if not has_book_h2h:
                stats["sans_books"] = stats.get("sans_books", 0) + 1
                continue

        pricing = await load_match_pricing(
            session, fixture_orm,
            home_pen_taker_override=pen_home,
            away_pen_taker_override=pen_away,
        )
        if pricing is None:
            logger.debug("process_scraped: no pricing for fixture %d — skipping", fixture_orm.id)
            continue

        # Cote ↔ allocation par identifiant Atlas, plus par nom.
        allocs = pricing.home_players + pricing.away_players
        alloc_by_id: dict[int, Any] = {alloc.player_id: alloc for alloc in allocs}
        # Recos d'avant la tâche 8 : player_id vide, nom au format bookmaker
        # (« K. Mbappé », « Samba, Floyd »). On les relie avec le même résolveur
        # que les cotes et on ENREGISTRE l'identifiant, sinon le passage suivant
        # recréerait la reco sous le nom Atlas (doublon + nouvelle alerte Telegram).
        alloc_squad = [SquadPlayer(api_id=a.player_id, name=a.player_name) for a in allocs]

        def _rec_pid(rec, alloc_squad=alloc_squad) -> int | None:
            pid = getattr(rec, "player_id", None)
            if pid is not None:
                return pid
            pid = resolve_odds_player(rec.player_name or "", alloc_squad)
            if pid is not None:
                rec.player_id = pid
            return pid

        # Recos joueur existantes de ce match, par (joueur Atlas, marché, pari).
        rec_by_pid: dict[tuple, Recommendation] = {}
        for r in all_recs:
            if r.fixture_id != fixture_orm.id or r.market_type == MarketType.H2H:
                continue
            pid = _rec_pid(r)
            if pid is None:
                continue
            k = (pid, r.market_type, getattr(r, "bet_type", "goal"))
            current = rec_by_pid.get(k)
            # Doublon hérité (deux graphies bookmaker) : garder la reco active.
            if current is None or (
                current.status not in ("pending", "approved")
                and r.status in ("pending", "approved")
            ):
                rec_by_pid[k] = r

        # Meilleure cote par (joueur Atlas, marché) tous bookmakers confondus.
        # Une cote non reliée (player_api_id vide) ne produit aucune reco.
        # Meilleure cote par joueur x marché x VARIANTE (avec sub / sans sub).
        best_odds_map: dict[tuple[int, str, str], dict] = {}
        # Toutes les cotes de chaque book, même clé : observation du marché.
        cotes_par_book: dict[tuple[int, str, str], dict[str, float]] = {}
        odds_total = 0
        odds_unresolved = 0
        unresolved_names: set[str] = set()
        # Le taux d'alerte ne compte que les cotes fraîches : une vieille ligne
        # d'un bookmaker qui ne cote plus ce match n'est pas un incident actuel.
        fresh_cutoff = now - timedelta(hours=_ODDS_MAX_AGE_HOURS)
        for o in odds_rows:
            is_fresh = o.scraped_at is not None and o.scraped_at >= fresh_cutoff
            if is_fresh:
                odds_total += 1
            if o.player_api_id is None:
                if is_fresh:
                    odds_unresolved += 1
                    unresolved_names.add(o.player_name)
                continue
            key = (o.player_api_id, o.market_type, o.variant)
            cotes_par_book.setdefault(key, {})[o.bookmaker] = o.odds
            existing = best_odds_map.get(key)
            if existing is None or o.odds > existing["odds"]:
                best_odds_map[key] = {
                    "player_name": o.player_name,
                    "market_type": o.market_type,
                    "odds": o.odds,
                    "bookmaker": o.bookmaker,
                }
        if odds_unresolved:
            logger.warning(
                "process_scraped: fixture %d — %d/%d cotes joueur non reliées à l'Atlas",
                fixture_orm.id, odds_unresolved, odds_total,
            )
        alert_unresolved_odds(
            fixture_orm.id,
            f"{fixture_orm.home_team} vs {fixture_orm.away_team}",
            odds_total, odds_unresolved, unresolved_names,
        )

        seen_value_keys: set[tuple] = set()
        seen_player_keys: set[tuple] = set()

        for (player_api_id, bet_type, variant), odds_entry in best_odds_map.items():
            market_odds = odds_entry["odds"]
            bookmaker = odds_entry["bookmaker"]

            if market_odds <= 1 or market_odds < min_odds or market_odds > max_odds:
                continue

            alloc = alloc_by_id.get(player_api_id)
            if not alloc or alloc.position == "GK":
                continue

            if bet_type == "goalscorer":
                fair_odds_std = alloc.fair_odds_goal
                probability_std = alloc.prob_goal
                lambda_val = alloc.lambda_total
                has_form = alloc.has_form_goal
                fair_odds_ss = alloc.fair_odds_goal_supersub
                probability_ss = alloc.p_goal_supersub
            elif bet_type == "assist":
                fair_odds_std = alloc.fair_odds_assist
                probability_std = alloc.prob_assist
                lambda_val = alloc.lambda_assist
                has_form = alloc.has_form_assist
                fair_odds_ss = alloc.fair_odds_assist_supersub
                probability_ss = alloc.p_assist_supersub
            else:
                continue

            matches = alloc.matches_played
            if matches >= 10 and has_form:
                confidence = 0.85
            elif matches >= 5:
                confidence = 0.70
            elif matches >= 3:
                confidence = 0.55
            elif matches >= 1:
                confidence = 0.40
            else:
                confidence = 0.25

            # Une cote de book ne se compare qu'à la cote Ev0 de la même
            # variante : cote « ou son remplaçant » -> reco SUPERSUB, cote sans
            # sub -> reco STANDARD. Avant le 24/11/2026 chaque cote produisait
            # les deux recos, quelle que soit sa variante : une cote sans sub
            # (plus haute) jugée contre notre cote avec sub fabriquait de la
            # fausse value.
            if variant == AVEC_SUB:
                candidates = ((MarketType.SUPERSUB, probability_ss, fair_odds_ss),)
            else:
                candidates = ((MarketType.STANDARD, probability_std, fair_odds_std),)
            for mkt_type, probability, fair_odds in candidates:
                if not fair_odds or fair_odds <= 1 or probability <= 0:
                    continue

                edge = calculate_edge(fair_odds, market_odds)
                ev = round(ev_anytime(probability, market_odds), 4)
                is_value = edge >= min_edge
                # Observation seulement : ne change ni is_value ni l'edge.
                obs_marche = observation_marche(
                    bet_type, probability,
                    cotes_par_book.get((player_api_id, bet_type, variant), {}),
                    market_odds,
                )

                rec_key = (player_api_id, mkt_type, bet_type)
                existing_rec = rec_by_pid.get(rec_key)

                if is_value:
                    seen_player_keys.add(rec_key)

                    if existing_rec is None:
                        new_rec = Recommendation(
                            fixture_id=fixture_orm.id,
                            player_id=alloc.player_id,
                            player_name=alloc.player_name,
                            market_type=mkt_type,
                            bet_type=bet_type,
                            lambda_intensity=round(lambda_val, 4),
                            fair_probability=round(probability, 4),
                            fair_odds=fair_odds,
                            best_bookmaker=bookmaker,
                            best_odds=market_odds,
                            edge=edge,
                            classification="VALUE",
                            confidence=confidence,
                            xg_source=pricing.xg_source,
                            is_pen_taker=alloc.is_pen_taker,
                            explanation={
                                "model": "top_down_v2",
                                "xg_source": pricing.xg_source,
                                "lambda": round(lambda_val, 4),
                                "is_pen_taker": alloc.is_pen_taker,
                                "bet_type": bet_type,
                                "market_type": mkt_type.value,
                                "ev_anytime": ev,
                                "marche": obs_marche,
                            },
                            generated_utc=now,
                            status="pending",
                        )
                        session.add(new_rec)
                        rec_by_pid[rec_key] = new_rec
                        stats["created"] += 1
                        _record_movement(
                            "new", new_rec, fixture_orm, bet_type,
                            market_odds, bookmaker, edge,
                            previous_odds=None, previous_edge=None,
                        )

                    elif existing_rec.status == "expired":
                        existing_rec.player_id = alloc.player_id
                        # Réactive le pari (il réapparaît dans l'UI). Ne notifie
                        # que si la cote constitue un nouveau plus haut : une
                        # micro-variation autour du seuil n'est pas actionnable.
                        _prev_odds = existing_rec.alerted_odds or existing_rec.best_odds
                        _prev_edge = existing_rec.edge
                        _fires = should_alert(existing_rec.alerted_odds, market_odds)

                        existing_rec.status = "pending"
                        existing_rec.best_odds = market_odds
                        existing_rec.best_bookmaker = bookmaker
                        existing_rec.edge = edge
                        # Le prix du modele bouge aussi (compo, xG revu) : sans
                        # ces trois lignes, la reco garde son ancienne cote
                        # juste a cote du nouvel avantage, et les deux se
                        # contredisent — l'avantage affiche ne se deduit plus
                        # des nombres affiches (4 797 lignes sur 9 724 au
                        # 08/09/2026).
                        existing_rec.lambda_intensity = round(lambda_val, 4)
                        existing_rec.fair_probability = round(probability, 4)
                        existing_rec.fair_odds = fair_odds
                        existing_rec.confidence = confidence
                        existing_rec.generated_utc = now
                        _noter_marche(existing_rec, obs_marche)
                        stats["resurrected"] += 1

                        if _fires:
                            _record_movement(
                                "rise", existing_rec, fixture_orm, bet_type,
                                market_odds, bookmaker, edge,
                                previous_odds=_prev_odds, previous_edge=_prev_edge,
                            )

                    else:
                        existing_rec.player_id = alloc.player_id
                        # Les autres books bougent même quand la meilleure
                        # cote ne bouge pas : l'observation suit toujours.
                        _noter_marche(existing_rec, obs_marche)
                        # pending or approved — update if odds/edge changed
                        if (
                            abs(market_odds - existing_rec.best_odds) > 0.001
                            or abs(edge - existing_rec.edge) > 0.001
                        ):
                            _prev_odds = existing_rec.alerted_odds or existing_rec.best_odds
                            _prev_edge = existing_rec.edge
                            _fires = should_alert(existing_rec.alerted_odds, market_odds)

                            existing_rec.best_odds = market_odds
                            existing_rec.best_bookmaker = bookmaker
                            existing_rec.edge = edge
                            # Meme raison que plus haut : le prix du modele doit
                            # suivre l'avantage qu'il a servi a calculer, sinon
                            # la ligne se contredit elle-meme.
                            existing_rec.lambda_intensity = round(lambda_val, 4)
                            existing_rec.fair_probability = round(probability, 4)
                            existing_rec.fair_odds = fair_odds
                            existing_rec.confidence = confidence
                            stats["updated"] += 1

                            if _fires:
                                _record_movement(
                                    "rise", existing_rec, fixture_orm, bet_type,
                                    market_odds, bookmaker, edge,
                                    previous_odds=_prev_odds, previous_edge=_prev_edge,
                                )

        # Expire pending/approved recs for players that appeared in fresh odds but are no longer EV+
        active_pids: set[int] = {pid for (pid, _, _) in best_odds_map}
        for rec in all_recs:
            if rec.fixture_id != fixture_orm.id or rec.market_type == MarketType.H2H:
                continue
            if rec.status not in ("pending", "approved"):
                continue
            pid = _rec_pid(rec)
            if pid is None:
                # Reco d'avant la tâche 8 que le résolveur ne relie à aucun
                # joueur coté (nom ambigu ou joueur absent de l'effectif) :
                # plus suivable, elle resterait « en attente » figée jusqu'au
                # coup d'envoi. On l'expire dès que le match a des cotes fraîches.
                if active_pids:
                    rec.status = "expired"
                    stats["expired"] += 1
                continue
            if pid not in active_pids:
                continue
            # Clé (joueur, marché, pari) — DOIT correspondre à seen_player_keys
            # (bug du 12/07 : une clé qui ne matchait jamais expirait puis
            # ressuscitait tout value bet stable à chaque tick).
            rec_key = (pid, rec.market_type, getattr(rec, "bet_type", "goal"))
            if rec_key in seen_player_keys and rec_by_pid.get(rec_key) is rec:
                continue
            # Plus value — ou doublon hérité d'une autre graphie bookmaker.
            rec.status = "expired"
            stats["expired"] += 1

        # --- H2H recommendations (Poisson / team xG) ---
        h2h_recs = await _generate_h2h_recs(
            fixture_id=fixture_orm.id,
            lh=pricing.home_match_xg,
            la=pricing.away_match_xg,
            session=session,
            home_team=fixture_orm.home_team,
            away_team=fixture_orm.away_team,
        )
        for h2h in h2h_recs:
            outcome = h2h["outcome"]
            rec_key = (fixture_orm.id, h2h["display_name"], "h2h", "goal")
            existing_rec = rec_by_key.get(rec_key)

            if h2h["edge"] < 0:
                # Market no longer offers value — expire existing active rec
                if existing_rec and existing_rec.status in ("pending", "approved"):
                    existing_rec.status = "expired"
                    stats["expired"] += 1
                continue

            seen_value_keys.add(rec_key)

            if existing_rec is None:
                new_rec = Recommendation(
                    fixture_id=fixture_orm.id,
                    player_name=h2h["display_name"],
                    market_type="h2h",
                    lambda_intensity=h2h["lambda_intensity"],
                    fair_probability=h2h["fair_prob"],
                    fair_odds=h2h["fair_odds"],
                    best_bookmaker=h2h["best_bookmaker"],
                    best_odds=h2h["best_odds"],
                    edge=h2h["edge"],
                    classification=h2h["classification"],
                    confidence=0.0,
                    xg_source=pricing.xg_source,
                    is_pen_taker=False,
                    explanation={
                        "model": "poisson_h2h",
                        "xg_source": pricing.xg_source,
                        "lambda_home": round(pricing.home_match_xg, 4),
                        "lambda_away": round(pricing.away_match_xg, 4),
                        "outcome": outcome,
                    },
                    generated_utc=now,
                    status="pending",
                )
                session.add(new_rec)
                rec_by_key[rec_key] = new_rec
                stats["created"] += 1

            elif existing_rec.status == "expired":
                existing_rec.status = "pending"
                existing_rec.player_name = h2h["display_name"]
                existing_rec.best_odds = h2h["best_odds"]
                existing_rec.best_bookmaker = h2h["best_bookmaker"]
                existing_rec.edge = h2h["edge"]
                existing_rec.generated_utc = now
                stats["resurrected"] += 1

            else:
                existing_rec.player_name = h2h["display_name"]
                if (
                    abs(h2h["best_odds"] - existing_rec.best_odds) > 0.001
                    or abs(h2h["edge"] - existing_rec.edge) > 0.001
                ):
                    existing_rec.best_odds = h2h["best_odds"]
                    existing_rec.best_bookmaker = h2h["best_bookmaker"]
                    existing_rec.edge = h2h["edge"]
                    stats["updated"] += 1

    await session.commit()

    try:
        from app.notifications import notify_value_movements

        await notify_value_movements(movements)
    except Exception as exc:
        logger.warning("Envoi des mouvements value échoué: %s", exc)

    return stats
