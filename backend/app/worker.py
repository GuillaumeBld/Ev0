"""Background worker for scheduled data ingestion.

Runs periodic jobs via APScheduler:
- Fixtures sync (daily at 06:00 UTC) — Bzzoiro as sole calendar source
- Player stats update (daily at 07:00 UTC)
- Match events sync (daily at 08:00 UTC)
- Odds snapshots (hourly for upcoming matches)
- Recommendation generation (every 2 hours)
"""

import asyncio
import html
import json
import logging
from datetime import UTC, date, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.cache import close_redis
from app.config import settings
from app.db import DATABASE_URL, async_session, engine
from app.ingestion.auto_settle import settle_approved_recommendations
from app.ingestion.bzzoiro.aggregate import aggregate_all_leagues
from app.ingestion.bzzoiro.client import BzzoiroClient
from app.ingestion.bzzoiro.coverage_check import check_coverage
from app.ingestion.bzzoiro.expansion_scope import expansion_league_ids
from app.ingestion.bzzoiro.sync_events import sync_events
from app.ingestion.bzzoiro.sync_player_stats import sync_player_stats
from app.ingestion.bzzoiro.sync_players import sync_players
from app.ingestion.bzzoiro.sync_predictions import sync_predictions
from app.ingestion.bzzoiro.sync_fixtures_from_bzz import sync_fixtures_from_bzz
from app.ingestion.bzzoiro.sync_reference import sync_leagues, sync_teams
from app.ingestion.bzzoiro.sync_bzzoiro_odds import sync_bzzoiro_odds
from app.ingestion.bzzoiro.sync_bzzoiro_lineups import sync_bzzoiro_lineups
from app.ingestion.bzzoiro.resolve_lineup_slots import resoudre_compos
from app.ingestion.bzzoiro.sync_match_detail import (
    sync_apres_match,
    sync_avant_match,
    sync_xg_apres_match,
)
from app.ingestion.bzzoiro.sync_incidents import sync_incidents
from app.ingestion.bzzoiro.sync_wc_squads import sync_wc_squads
from app.ingestion.bzzoiro.constants import (
    INTERNATIONAL_LEAGUE_INTERNAL_ID_LIST,
    TARGET_LEAGUE_INTERNAL_ID_LIST,
)
from app.ingestion.bzzoiro.league_registry import LEAGUE_REGISTRY
from app.scripts.rebuild_team_registry import (
    EFFECTIFS_STRICTS,
    SegmentationError,
    attach_european,
    attach_league_clubs,
    rebuild,
)
from app.ingestion.storage import (
    store_match_events,
    store_recommendation,
)
from app.ingestion.transfermarkt.failure_surface import surface_failure
from app.ingestion.transfermarkt.resolve_clubs import resolve_and_store_club_ids
from app.ingestion.transfermarkt.schedule import should_run_today
from app.ingestion.transfermarkt.sync_squads import sync_squads
from app.models.canonical_teams import CanonicalTeam
from app.models.settings import UserSettings
from app.models.squad_sync import SquadSyncRun
from app.scripts.transfermarkt_career import TransfermarktClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Defaults (used when no user settings exist)
DEFAULT_LEAGUES = ["ligue_1", "premier_league", "bundesliga", "la_liga", "serie_a", "champions_league", "world_cup_2026"]

_LEAGUE_ALIASES = {"ligue1": "ligue_1", "ligue-1": "ligue_1"}


def normalize_league_key(key: str) -> str:
    """Normalize a league key, resolving legacy aliases."""
    return _LEAGUE_ALIASES.get(key, key)




async def _load_user_settings() -> dict[str, str]:
    """Load all user settings from the database."""
    try:
        async with async_session() as session:
            result = await session.execute(select(UserSettings))
            rows = result.scalars().all()
            return {row.key: row.value for row in rows}
    except Exception as exc:
        logger.warning("Failed to load user settings, using defaults: %s", exc)
        return {}


def _get_leagues(user_settings: dict[str, str]) -> list[str]:
    """Get active leagues from user settings or defaults."""
    raw = user_settings.get("active_leagues", "")
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and parsed:
                return [normalize_league_key(lg) for lg in parsed]
        except (json.JSONDecodeError, TypeError):
            # Comma-separated fallback
            leagues = [lg.strip() for lg in raw.split(",") if lg.strip()]
            if leagues:
                return [normalize_league_key(lg) for lg in leagues]
    return DEFAULT_LEAGUES


# ── Job 1: Fixtures Sync (Bzzoiro) ───────────────────────────────


async def job_sync_fixtures():
    """Create missing Fixtures and resolve placeholder team names from BzzEvents.

    Bzzoiro is the authoritative fixture calendar source. This job replaces
    the legacy The Odds API sync.
    """
    logger.info("=== Starting fixture sync (Bzzoiro) ===")
    try:
        async with async_session() as session:
            created, updated = await sync_fixtures_from_bzz(session)
            logger.info(
                "=== Fixture sync complete: %d created, %d updated ===",
                created, updated,
            )
    except Exception as exc:
        logger.error("job_sync_fixtures: %s", exc, exc_info=True)


# ── Job 2b: Match Events Sync ─────────────────────────────────────


async def job_sync_match_events():
    """Sync match events (goals, assists) for finished fixtures via Bzzoiro incidents.

    Covers all Bzzoiro-sourced fixtures (external_id="bzz_*"), including WC2026.
    """
    logger.info("=== Starting match events sync (Bzzoiro incidents) ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping match events sync")
        return
    try:
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            processed = await sync_incidents(session, client, limit=100)
            logger.info("sync_incidents: %d fixtures processed", processed)
    except Exception as exc:
        logger.error("Error syncing match events: %s", exc, exc_info=True)
    logger.info("=== Match events sync complete ===")


# ── Job 4: Recommendation Generation ─────────────────────────────


async def job_generate_recommendations():
    """Generate betting recommendations for upcoming matches.

    Pipeline:
    1. Load upcoming fixtures (next 48h)
    2. For each fixture, load latest player stats + best odds
    3. Run recommendation engine
    4. Store results in DB
    """
    logger.info("=== Starting recommendation generation ===")

    if not settings.odds_api_key:
        logger.warning(
            "ODDS_API_KEY not configured — The Odds API snapshots are skipped. "
            "Recommendations will use direct/Unibet LVS odds from the DB."
        )

    try:
        from app.services.recommendation_service import get_recommendations_for_date
        from app.strategy.selector import RecommendationFilter

        user_settings = await _load_user_settings()

        # Build filter from user settings (fall back to defaults)
        filter_config = RecommendationFilter(
            min_edge=float(user_settings.get("min_edge", settings.min_edge_threshold)),
            min_confidence=float(user_settings.get("min_confidence", 0.50)),
            min_odds=float(user_settings.get("min_odds", 1.3)),
            max_odds=float(user_settings.get("max_odds", 15.0)),
            leagues=_get_leagues(user_settings),
        )
        logger.info(
            "Recommendation filter: min_edge=%.2f, min_conf=%.2f, odds=[%.1f-%.1f], leagues=%s",
            filter_config.min_edge,
            filter_config.min_confidence,
            filter_config.min_odds,
            filter_config.max_odds,
            filter_config.leagues,
        )

        # Generate for today
        now = datetime.now(UTC)

        recs, metadata = await async_session_scoped_call(
            get_recommendations_for_date, now, filter_config
        )

        logger.info(
            "Generated %d recommendations (fixtures=%s, players=%s, odds=%s)",
            len(recs),
            metadata.get("fixtures_count", 0),
            metadata.get("player_stats_count", 0),
            metadata.get("total_odds_entries", 0),
        )

        # Store recommendations in DB
        if recs:
            stored = 0
            skipped = 0
            async with async_session() as session:
                from types import SimpleNamespace

                from app.models.fixtures import Fixture
                from app.models.recommendations import Recommendation
                result = await session.execute(select(Fixture))
                fixtures_by_ext = {
                    f.external_id: SimpleNamespace(
                        id=f.id,
                        home_team=f.home_team,
                        away_team=f.away_team,
                        kickoff_utc=f.kickoff_utc,
                    )
                    for f in result.scalars().all()
                }

                # Load existing pending/approved recommendations to avoid duplicates
                existing_result = await session.execute(
                    select(
                        Recommendation.fixture_id,
                        Recommendation.player_name,
                        Recommendation.market_type,
                    ).where(Recommendation.status.in_(["pending", "approved"]))
                )
                existing_keys: set[tuple] = {
                    (row.fixture_id, row.player_name, row.market_type)
                    for row in existing_result
                }

                # Perplexity pre-match enrichment (once per fixture for VALUE recs)
                from app.ingestion.perplexity_enricher import enrich_fixture_context

                _value_by_fixture: dict[str, list[dict]] = {}
                for _vr in recs:
                    if _vr.get("classification") == "VALUE" and _vr.get("fixture_id"):
                        _value_by_fixture.setdefault(_vr["fixture_id"], []).append(_vr)

                _perp_ctx: dict[str, dict] = {}
                for _ext_id, _frecs in _value_by_fixture.items():
                    _fx = fixtures_by_ext.get(_ext_id)
                    if not _fx:
                        continue
                    _kickoff = _fx.kickoff_utc.strftime("%Y-%m-%d") if _fx.kickoff_utc else ""
                    _players = [
                        {
                            "name": _r["player_name"],
                            "team": _r.get("team", ""),
                            "market": _r.get("market_type", ""),
                        }
                        for _r in _frecs
                    ]
                    _perp_ctx[_ext_id] = await enrich_fixture_context(
                        home_team=_fx.home_team,
                        away_team=_fx.away_team,
                        kickoff_date=_kickoff,
                        players=_players,
                    )

                for _vr in recs:
                    if _vr.get("classification") != "VALUE":
                        continue
                    _pctx = _perp_ctx.get(_vr.get("fixture_id", ""), {}).get(
                        _vr.get("player_name", "")
                    )
                    if not _pctx:
                        continue
                    _cs = _pctx.get("context_score", 1.0)
                    _vr["confidence"] = round(min(1.0, _vr.get("confidence", 0.5) * _cs), 4)
                    if _cs <= 0.15:
                        _vr["classification"] = "NO_VALUE"
                    _vr.setdefault("explanation", {})["perplexity"] = {
                        "confirmed_starter": _pctx.get("confirmed_starter"),
                        "injury_risk": _pctx.get("injury_risk"),
                        "recent_form": _pctx.get("recent_form"),
                        "context_score": _cs,
                        "notes": _pctx.get("notes", ""),
                    }

                for rec in recs:
                    fixture_ext_id = rec.get("fixture_id", "")
                    fixture = fixtures_by_ext.get(fixture_ext_id)
                    fixture_id = fixture.id if fixture else 0
                    player_name = rec.get("player_name", "")
                    market_type = rec.get("market_type", "")

                    if (fixture_id, player_name, market_type) in existing_keys:
                        skipped += 1
                        continue

                    try:
                        await store_recommendation(
                            session,
                            fixture_id=fixture_id,
                            player_name=player_name,
                            market_type=market_type,
                            pricing_result={
                                "lambda_intensity": rec.get("lambda_intensity", 0),
                                "probability": rec.get("fair_probability", 0),
                                "fair_odds": rec.get("fair_odds", 0),
                                "explanation": rec.get("explanation", {}),
                            },
                            best_bookmaker=rec.get("best_bookmaker", ""),
                            best_odds=rec.get("market_odds", 0),
                            edge=rec.get("edge", 0),
                            xg_source=rec.get("xg_source"),
                            is_pen_taker=rec.get("is_pen_taker", False) or False,
                            confidence=rec.get("confidence"),
                            classification=rec.get("classification"),
                        )
                        existing_keys.add((fixture_id, player_name, market_type))
                        stored += 1
                        # Note : pas de notification ici. Les alertes VALUE sont
                        # émises par process_scraped_fixtures (canal unique) —
                        # ce job n'est de toute façon pas planifié.
                    except Exception as exc:
                        logger.warning("Failed to store recommendation: %s", exc)
                        await session.rollback()

            logger.info(
                "Stored %d/%d recommendations (%d duplicates skipped)",
                stored, len(recs), skipped,
            )

    except Exception as exc:
        logger.error("Error generating recommendations: %s", exc, exc_info=True)

    await _controler_coherence_paris()

    logger.info("=== Recommendation generation complete ===")


async def _controler_coherence_paris() -> None:
    """Les cotes et les recommandations tiennent-elles debout ?

    Pendant du controle du calendrier, sur les deux tables qui portent
    l'argent. Les autres garde-fous mesurent le DEBIT — fraicheur des cotes,
    nombre de recommandations en 24h — et restent muets quand ce qui arrive est
    faux : au 07/09/2026, des matchs inventes AUGMENTAIENT ces compteurs.

    Perimetre : les cotes du jour et les recommandations vivantes sur des
    matchs a venir. Une ligne reglee est une trace de ce qui a ete decide ; la
    signaler chaque jour serait du bruit, et la corriger falsifierait
    l'historique.
    """
    try:
        from app.alerts import send_alert
        from app.models.fixtures import Fixture
        from app.models.match_odds import MatchOddsSnapshot
        from app.models.recommendations import Recommendation
        from app.services.coherence_paris import (
            CoteAControler,
            RecommandationAControler,
            controler_cotes,
            controler_recommandations,
            resumer,
        )

        depuis = datetime.now(UTC) - timedelta(days=1)
        async with async_session() as session:
            cotes_brutes = (await session.execute(
                select(
                    MatchOddsSnapshot.id,
                    MatchOddsSnapshot.fixture_id,
                    MatchOddsSnapshot.bookmaker,
                    MatchOddsSnapshot.market_type,
                    MatchOddsSnapshot.outcome,
                    MatchOddsSnapshot.odds,
                    MatchOddsSnapshot.snapshot_utc,
                ).where(MatchOddsSnapshot.snapshot_utc >= depuis)
            )).all()

            recos_brutes = (await session.execute(
                select(
                    Recommendation.id,
                    Recommendation.fixture_id,
                    Recommendation.player_name,
                    Recommendation.fair_probability,
                    Recommendation.fair_odds,
                    Recommendation.best_odds,
                    Recommendation.edge,
                )
                .join(Fixture, Fixture.id == Recommendation.fixture_id)
                .where(
                    Fixture.status == "scheduled",
                    Recommendation.status.in_(["pending", "approved"]),
                )
            )).all()

        violations_cotes = controler_cotes([
            CoteAControler(i, fid, bm, mt, out, odds, snap)
            for i, fid, bm, mt, out, odds, snap in cotes_brutes
            if odds is not None and snap is not None
        ])
        violations_recos = controler_recommandations([
            RecommandationAControler(i, fid, nom, proba, juste, marche, avantage)
            for i, fid, nom, proba, juste, marche, avantage in recos_brutes
            if None not in (proba, juste, marche, avantage)
        ])

        for violations, quoi in (
            (violations_cotes, "Cotes"),
            (violations_recos, "Recommandations"),
        ):
            if violations:
                message = resumer(violations, quoi)
                logger.error("Coherence %s: %s", quoi.lower(), message)
                await send_alert(message, channel="incidents")
            else:
                logger.info("Coherence %s: rien a signaler", quoi.lower())
    except Exception as exc:
        logger.error("Controle de coherence cotes/recos en echec: %s", exc, exc_info=True)


async def async_session_scoped_call(func, dt, filter_config):
    """Call get_recommendations_for_date with a fresh DB session."""
    async with async_session() as session:
        return await func(dt, session, filter_config)


# ── Job 5: Autopilot Run ──────────────────────────────────────────


async def job_autopilot_run():
    """Every 2h: run the RL agent on today's pending VALUE recommendations.

    Creates AutopilotDecision records in paper mode and auto-approves them.
    Only runs when autopilot_enabled=true in user settings.
    """
    logger.info("=== Starting autopilot run ===")

    try:
        user_settings = await _load_user_settings()
        if user_settings.get("autopilot_enabled") != "true":
            logger.info("Autopilot disabled — skipping run")
            return

        from app.autopilot.agent import ACTIONS
        from app.autopilot.features import extract_features_with_context
        from app.autopilot.trainer import _compute_stake, _load_agent, weights_exist

        if not weights_exist():
            logger.warning("Autopilot weights not found — skipping run (train first)")
            return

        agent = _load_agent()
        mode = user_settings.get("autopilot_mode", "paper")

        from app.models.autopilot import AutopilotDecision
        from app.models.fixtures import Fixture
        from app.models.player_odds_snapshot import PlayerOddsSnapshot as OddsSnapshot
        from app.models.recommendations import Recommendation

        async with async_session() as session:
            # Look at all pending VALUE recs whose fixture hasn't kicked off yet,
            # not just today's — ensures recs generated yesterday are still acted on.
            from app.models.fixtures import Fixture as _Fixture
            stmt = (
                select(Recommendation)
                .join(_Fixture, Recommendation.fixture_id == _Fixture.id)
                .where(
                    Recommendation.classification == "VALUE",
                    Recommendation.status == "pending",
                    _Fixture.kickoff_utc > datetime.now(UTC),
                )
                .order_by(Recommendation.edge.desc())
            )
            result = await session.execute(stmt)
            recs = list(result.scalars().all())

            if not recs:
                logger.info("Autopilot: no pending VALUE recommendations today")
                return

            # Load fixtures for names
            fixture_ids = list({r.fixture_id for r in recs})
            fx_result = await session.execute(
                select(Fixture).where(Fixture.id.in_(fixture_ids))
            )
            fixture_map = {fx.id: fx for fx in fx_result.scalars().all()}

            # Get current bankroll balance
            from app.models.bankroll import BankrollEntry
            bal_result = await session.execute(
                select(BankrollEntry).order_by(BankrollEntry.transacted_utc.desc()).limit(1)
            )
            latest_entry = bal_result.scalar_one_or_none()
            bankroll = latest_entry.balance_after if latest_entry else 1000.0

            from app.notifications import notify_autopilot_run

            # Load stats for scorecard
            from app.models.autopilot import AutopilotDecision as _AD
            stats_result = await session.execute(
                select(
                    _AD.result,
                    _AD.pnl,
                    _AD.stake,
                ).where(_AD.result.isnot(None))
            )
            _stats_rows = stats_result.all()
            _sc_settled = len(_stats_rows)
            _sc_won = sum(1 for r in _stats_rows if r.result == "won")
            _sc_total_pnl = sum(r.pnl or 0.0 for r in _stats_rows)
            _sc_staked = sum(r.stake or 0.0 for r in _stats_rows if r.result != "void")

            # Count fine-tune runs
            from app.models.autopilot import AutopilotDecision as _AD2
            ft_result = await session.execute(
                select(_AD2.id).where(_AD2.trained_on.is_(True)).limit(1)
            )
            # Approximate: count distinct fine-tune batches via settings
            _ft_setting_result = await session.execute(
                select(UserSettings).where(UserSettings.key == "autopilot_fine_tune_runs")
            )
            _ft_row = _ft_setting_result.scalar_one_or_none()
            _sc_ft_runs = int(_ft_row.value) if _ft_row else 0

            # Build all rec dicts up front for contextual features
            all_rec_dicts = []
            for rec in recs:
                all_rec_dicts.append({
                    "edge": rec.edge,
                    "confidence": rec.confidence,
                    "best_odds": rec.best_odds,
                    "fair_odds": rec.fair_odds,
                    "fair_probability": rec.fair_probability,
                    "lambda_intensity": rec.lambda_intensity,
                    "market_type": rec.market_type,
                    "explanation": rec.explanation or {},
                })

            decisions_made = 0
            bets_this_run: list[dict] = []
            for rec, rec_dict in zip(recs, all_rec_dicts):
                import json as _json

                # Query odds history for this player+market+fixture
                odds_stmt = (
                    select(OddsSnapshot.odds)
                    .where(
                        OddsSnapshot.fixture_id == rec.fixture_id,
                        OddsSnapshot.player_name == rec.player_name,
                        OddsSnapshot.market_type == rec.market_type,
                    )
                    .order_by(OddsSnapshot.scraped_at.asc())
                )
                odds_result = await session.execute(odds_stmt)
                odds_history = [row[0] for row in odds_result.all()]

                features = extract_features_with_context(rec_dict, all_rec_dicts, odds_history or None)
                # In paper mode, always explore so the agent accumulates real
                # outcomes and can fine-tune.  Live mode uses greedy inference.
                action_idx = agent.act(features, explore=(mode == "paper"))
                fraction = ACTIONS[action_idx]
                stake = _compute_stake(action_idx, rec_dict, bankroll)

                fx = fixture_map.get(rec.fixture_id)
                fixture_name = f"{fx.home_team} vs {fx.away_team}" if fx else str(rec.fixture_id)
                league = fx.league if fx else ""

                decision = AutopilotDecision(
                    recommendation_id=rec.id,
                    features_json=_json.dumps(features.tolist()),
                    action_idx=action_idx,
                    kelly_fraction=fraction,
                    stake=stake,
                    best_odds=rec.best_odds,
                    mode=mode,
                    player_name=rec.player_name,
                    fixture_name=fixture_name,
                    market_type=rec.market_type,
                    league=league,
                    created_utc=datetime.now(UTC),
                )
                session.add(decision)

                # Auto-approve recommendation if agent decided to bet
                if action_idx > 0 and stake > 0:
                    rec.status = "approved"
                    rec.decided_utc = datetime.now(UTC)
                    decisions_made += 1
                    bets_this_run.append({
                        "player_name": rec.player_name,
                        "fixture_name": fixture_name,
                        "market_type": rec.market_type,
                        "best_odds": rec.best_odds,
                        "edge": rec.edge,
                        "stake": stake,
                        "action_idx": action_idx,
                    })

            await session.commit()
            logger.info(
                "Autopilot run: evaluated %d recs, approved %d bets (mode=%s)",
                len(recs), decisions_made, mode,
            )

            # Un seul message pour tout le run (scorecard non répété)
            await notify_autopilot_run(
                bets=bets_this_run,
                mode=mode,
                settled=_sc_settled,
                won=_sc_won,
                total_pnl=_sc_total_pnl,
                staked_total=_sc_staked,
                fine_tune_runs=_sc_ft_runs,
            )

    except Exception as exc:
        logger.error("Error in autopilot run: %s", exc, exc_info=True)

    logger.info("=== Autopilot run complete ===")


# ── Job 6: Autopilot Settle ───────────────────────────────────────


async def job_autopilot_settle():
    """Daily at 09:00 UTC: settle paper trades from match events.

    Finds AutopilotDecisions where result is NULL and linked fixture is finished.
    Checks MatchEvent table for goals/assists. Updates result + pnl + reward.
    Triggers fine_tune_from_db() when >= 10 new decisions are settled.
    """
    logger.info("=== Starting autopilot settle ===")

    try:
        from app.autopilot.trainer import fine_tune_from_db
        from app.ingestion.auto_settle import _names_match
        from app.ingestion.bzzoiro.sync_incidents import SENTINEL_UNAVAILABLE_TYPE
        from app.models.autopilot import AutopilotDecision
        from app.models.fixtures import Fixture
        from app.models.match_events import MatchEvent
        from app.models.recommendations import Recommendation

        async with async_session() as session:
            # Find unsettled decisions linked to a recommendation
            stmt = (
                select(AutopilotDecision, Recommendation, Fixture)
                .join(
                    Recommendation,
                    AutopilotDecision.recommendation_id == Recommendation.id,
                    isouter=True,
                )
                .join(Fixture, Recommendation.fixture_id == Fixture.id, isouter=True)
                .where(
                    AutopilotDecision.result.is_(None),
                    AutopilotDecision.recommendation_id.isnot(None),
                    Fixture.status == "finished",
                )
            )
            result = await session.execute(stmt)
            rows = result.all()

            if not rows:
                logger.info("Autopilot settle: no unsettled decisions with finished fixtures")
                return

            logger.info("Autopilot settle: %d decisions to settle", len(rows))

            settled_count = 0
            batch_won = 0
            batch_lost = 0
            batch_pnl = 0.0
            # Par fixture : types d'events présents + nb d'events "but"
            # (cache — le backlog peut être gros)
            from sqlalchemy import func as sa_func
            _GOAL_TYPES = ("goal", "own_goal", "penalty_goal")
            _fixture_events_info: dict[int, dict] = {}
            for decision, rec, fixture in rows:
                if not rec or not fixture:
                    continue

                if fixture.id not in _fixture_events_info:
                    _ev_res = await session.execute(
                        select(MatchEvent.event_type, sa_func.count())
                        .where(MatchEvent.fixture_id == fixture.id)
                        .group_by(MatchEvent.event_type)
                    )
                    _counts = dict(_ev_res.all())
                    _fixture_events_info[fixture.id] = {
                        "types": set(_counts),
                        "goals": sum(_counts.get(t, 0) for t in _GOAL_TYPES),
                    }
                _ev_info = _fixture_events_info[fixture.id]

                # Couverture events COMPLÈTE exigée avant tout règlement :
                # régler sur des events partiels marque LOST des paris gagnants
                # (constaté le 09/07 : ~40% de couverture → 638 lost dont une
                # partie était en réalité gagnée).
                _complete = (
                    fixture.home_score is not None
                    and fixture.away_score is not None
                    and _ev_info["goals"] == fixture.home_score + fixture.away_score
                )
                if not _complete:
                    # Incidents définitivement indisponibles (404 Bzzoiro),
                    # jamais complétables → VOID. Sinon on attend le backfill.
                    if SENTINEL_UNAVAILABLE_TYPE in _ev_info["types"]:
                        decision.result = "void"
                        decision.pnl = 0.0
                        decision.reward = 0.0
                        decision.settled_at = datetime.now(UTC)
                        settled_count += 1
                    continue

                # Reward shaping for skip decisions (action_idx == 0)
                if decision.action_idx == 0:
                    # Map market_type → MatchEvent.event_type
                    _skip_market_to_event = {
                        "goalscorer": "goal",
                        "anytime_score": "goal",
                        "assist": "assist",
                        "anytime_assist": "assist",
                    }
                    _skip_event_type = _skip_market_to_event.get(
                        rec.market_type, rec.market_type
                    )

                    ev_skip_result = await session.execute(
                        select(MatchEvent).where(
                            MatchEvent.fixture_id == fixture.id,
                            MatchEvent.event_type == _skip_event_type,
                        )
                    )
                    would_have_won = any(
                        _names_match(ev.player_name, decision.player_name)
                        for ev in ev_skip_result.scalars().all()
                    )

                    if would_have_won:
                        # Skip was wrong — missed a winner
                        decision.result = "skip_wrong"
                        decision.pnl = 0.0
                        decision.reward = -0.01
                    else:
                        # Skip was right — avoided a loss
                        decision.result = "skip_correct"
                        decision.pnl = 0.0
                        decision.reward = 0.02

                    decision.settled_at = datetime.now(UTC)
                    settled_count += 1
                    continue

                # Map market_type → MatchEvent.event_type
                _market_to_event = {
                    "goalscorer": "goal",
                    "anytime_score": "goal",
                    "assist": "assist",
                    "anytime_assist": "assist",
                }
                _event_type = _market_to_event.get(rec.market_type, rec.market_type)

                # Check match events for outcome (même matching de noms que
                # le settlement principal : accents/tirets/2e prénom)
                ev_result = await session.execute(
                    select(MatchEvent).where(
                        MatchEvent.fixture_id == fixture.id,
                        MatchEvent.event_type == _event_type,
                    )
                )
                won = any(
                    _names_match(ev.player_name, rec.player_name)
                    for ev in ev_result.scalars().all()
                )

                result_str = "won" if won else "lost"
                stake = decision.stake or 0.0
                odds = decision.best_odds or rec.best_odds or 1.0
                pnl = round(stake * (odds - 1) if won else -stake, 2)

                # Approx bankroll at decision time for reward scaling
                reward = pnl / max(1000.0, 1.0)

                decision.result = result_str
                decision.pnl = pnl
                decision.reward = reward
                decision.settled_at = datetime.now(UTC)

                # Also update linked recommendation (always 10€ fixed stake for display)
                if rec.result is None:
                    rec.result = result_str
                    rec.pnl = round(10.0 * (decision.best_odds - 1) if won else -10.0, 2)
                    rec.settled_utc = datetime.now(UTC)

                settled_count += 1
                if result_str == "won":
                    batch_won += 1
                elif result_str == "lost":
                    batch_lost += 1
                batch_pnl += pnl

            await session.commit()
            logger.info("Autopilot settle: settled %d decisions", settled_count)

            if settled_count == 0:
                return

            # Load global stats for notifications
            from app.models.autopilot import AutopilotDecision as _AD
            from app.notifications import notify_autopilot_fine_tune, notify_autopilot_settle

            all_stats = await session.execute(
                select(_AD.result, _AD.pnl, _AD.stake).where(_AD.result.isnot(None))
            )
            _rows = all_stats.all()
            _total_settled = len(_rows)
            _total_won = sum(1 for r in _rows if r.result == "won")
            _total_pnl = sum(r.pnl or 0.0 for r in _rows)
            _total_staked = sum(r.stake or 0.0 for r in _rows if r.result != "void")

            _ft_setting = await session.execute(
                select(UserSettings).where(UserSettings.key == "autopilot_fine_tune_runs")
            )
            _ft_row = _ft_setting.scalar_one_or_none()
            _ft_runs = int(_ft_row.value) if _ft_row else 0

            await notify_autopilot_settle(
                batch_won=batch_won,
                batch_lost=batch_lost,
                batch_pnl=batch_pnl,
                total_settled=_total_settled,
                total_won=_total_won,
                total_pnl=_total_pnl,
                staked_total=_total_staked,
                fine_tune_runs=_ft_runs,
            )

            # Fine-tune if enough new data
            if settled_count >= 10:
                logger.info("Triggering fine_tune_from_db (settled=%d)", settled_count)
                ft_result = await fine_tune_from_db(session)
                logger.info("Fine-tune complete: %s", ft_result)

                # Increment fine-tune run counter
                _new_ft_runs = _ft_runs + 1
                if _ft_row:
                    _ft_row.value = str(_new_ft_runs)
                else:
                    session.add(UserSettings(key="autopilot_fine_tune_runs", value=str(_new_ft_runs)))
                await session.commit()

                await notify_autopilot_fine_tune(
                    decisions_used=ft_result["decisions_used"],
                    td_error_mean=ft_result["td_error_mean"],
                    fine_tune_runs=_new_ft_runs,
                    settled=_total_settled,
                    won=_total_won,
                    total_pnl=_total_pnl,
                    staked_total=_total_staked,
                )

    except Exception as exc:
        logger.error("Error in autopilot settle: %s", exc, exc_info=True)

    logger.info("=== Autopilot settle complete ===")


# ── Job: Expire Recommendations ───────────────────────────────────


async def job_expire_recommendations():
    """Every 5 min: expire pending recommendations whose fixture has kicked off."""
    from app.db import async_session
    from app.models.recommendations import Recommendation
    from app.models.fixtures import Fixture

    now = datetime.now(UTC)
    async with async_session() as session:
        result = await session.execute(
            select(Recommendation)
            .join(Fixture, Recommendation.fixture_id == Fixture.id)
            .where(
                Recommendation.status == "pending",
                Fixture.kickoff_utc <= now,
            )
        )
        recs = result.scalars().all()
        for rec in recs:
            rec.status = "expired"
        if recs:
            await session.commit()
            logger.info("Expired %d recommendations", len(recs))


async def job_refresh_recommendation_odds():
    """Every 30 min: update best_odds/edge on pending recs from fresh snapshots; expire EV-."""
    from app.db import async_session
    from app.models.fixtures import Fixture
    from app.models.player_odds_snapshot import PlayerOddsSnapshot
    from app.models.recommendations import Recommendation

    now = datetime.now(UTC)
    freshness_cutoff = now - timedelta(hours=2)

    async with async_session() as session:
        result = await session.execute(
            select(Recommendation)
            .join(Fixture, Recommendation.fixture_id == Fixture.id)
            .where(
                Recommendation.status == "pending",
                Fixture.kickoff_utc > now,
            )
        )
        recs = result.scalars().all()
        if not recs:
            return

        snap_result = await session.execute(
            select(
                PlayerOddsSnapshot.fixture_id,
                PlayerOddsSnapshot.player_name,
                PlayerOddsSnapshot.market_type,
                PlayerOddsSnapshot.bookmaker,
                PlayerOddsSnapshot.odds,
            ).where(PlayerOddsSnapshot.scraped_at >= freshness_cutoff)
        )
        odds_map: dict[tuple, tuple[float, str]] = {}
        for row in snap_result:
            key = (row.fixture_id, row.player_name, row.market_type)
            if key not in odds_map or row.odds > odds_map[key][0]:
                odds_map[key] = (row.odds, row.bookmaker)

        stale_cutoff = now - timedelta(hours=12)
        refreshed = expired_count = stale_expired = 0
        for rec in recs:
            key = (rec.fixture_id, rec.player_name, rec.market_type)
            if key not in odds_map:
                # No fresh snapshot — expire if match within 48h and odds older than 12h
                fixture_kickoff = getattr(rec, "_fixture_kickoff", None)
                last_snap_age = (now - rec.generated_utc).total_seconds() / 3600
                if last_snap_age > 12:
                    rec.status = "expired"
                    stale_expired += 1
                continue
            best_odds, best_bookmaker = odds_map[key]
            new_edge = best_odds * rec.fair_probability - 1
            rec.best_odds = best_odds
            rec.best_bookmaker = best_bookmaker
            rec.edge = new_edge
            if new_edge <= 0:
                rec.status = "expired"
                expired_count += 1
            refreshed += 1

        if refreshed or stale_expired:
            await session.commit()
            logger.info(
                "Refreshed odds on %d pending recs (%d expired EV-, %d expired stale)",
                refreshed, expired_count, stale_expired,
            )


async def job_auto_settle():
    """Every 3 hours: auto-settle approved recommendations via Understat."""
    logger.info("=== Starting auto-settle job ===")
    from app.models.fixtures import Fixture
    from app.alerts import send_alert

    try:
        async with async_session() as session:
            stats = await settle_approved_recommendations(session)

        settled = stats["settled"]
        logger.info("auto_settle: settled %d recommendations", settled)

        if settled > 0:
            await send_alert(
                f"✅ <b>[Ev0] Settlement automatique</b>\n\n"
                f"{settled} pari(s) réglé(s) :\n"
                f"• Gagnés : {stats['won']}\n"
                f"• Perdus : {stats['lost']}\n"
                f"• Voids : {stats['void']}",
                channel="autopilot",
            )

        # Alert if recs are stuck for fixtures finished >48h ago
        if stats["stuck_fixture_ids"]:
            now = datetime.now(UTC)
            async with async_session() as session:
                result = await session.execute(
                    select(Fixture).where(
                        Fixture.id.in_(stats["stuck_fixture_ids"]),
                        Fixture.kickoff_utc < now - timedelta(hours=48),
                    )
                )
                old_stuck = list(result.scalars().all())

            if old_stuck:
                names = "\n".join(
                    f"• {fx.home_team} vs {fx.away_team} ({fx.kickoff_utc.strftime('%d/%m')})"
                    for fx in old_stuck[:5]
                )
                await send_alert(
                    f"🚨 <b>[Ev0] Settlement bloqué</b>\n\n"
                    f"{len(old_stuck)} match(s) terminé(s) depuis >48h impossible(s) à settler :\n"
                    f"{names}\n\n"
                    f"Cause probable : PlayerMatchMinutes ou MatchEvents manquants.",
                    channel="incidents",
                )

    except Exception:
        logger.exception("auto_settle job failed")


# ── Job: Auto-Finish Fixtures ─────────────────────────────────────


async def job_auto_finish_fixtures():
    """Every 30 min: mark fixtures as finished if kickoff + 2h has passed.

    FotMob /api/leagues returns 404 so fixture statuses never update automatically.
    This time-based fallback ensures settlement can proceed for recent matches.
    Sends a Telegram alert listing which fixtures were auto-finished.
    """
    from app.models.fixtures import Fixture
    from app.alerts import send_alert

    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=2)

    async with async_session() as session:
        result = await session.execute(
            select(Fixture).where(
                or_(
                    and_(Fixture.status == "scheduled", Fixture.kickoff_utc < cutoff),
                    # Match resté « en cours » : la synchro des statuts a vu
                    # la mi-temps mais pas la fin. Sans ça il restait dans la
                    # liste des matchs en direct et n'était jamais réglé.
                    and_(Fixture.status == "live", Fixture.kickoff_utc < now - timedelta(hours=4)),
                )
            )
        )
        fixtures = list(result.scalars().all())

        if not fixtures:
            logger.debug("job_auto_finish_fixtures: no fixtures to auto-finish")
            return

        for fx in fixtures:
            fx.status = "finished"

        await session.commit()

        logger.info(
            "job_auto_finish_fixtures: auto-finished %d fixtures (kickoff + 2h passed)",
            len(fixtures),
        )

        # Message seulement pour les matchs qui portent un pari en attente de
        # règlement : avec 70 matchs par jour, annoncer chaque match terminé
        # noierait le canal.
        from app.models.recommendations import Recommendation

        avec_pari = set((await session.execute(
            select(Recommendation.fixture_id).where(
                Recommendation.fixture_id.in_([fx.id for fx in fixtures]),
                Recommendation.status.in_(["pending", "approved"]),
            ).distinct()
        )).scalars().all())
        concernes = [fx for fx in fixtures if fx.id in avec_pari]
        if not concernes:
            return
        names = "\n".join(
            f"• {fx.home_team} vs {fx.away_team} ({fx.kickoff_utc.strftime('%d/%m %H:%M')} UTC)"
            for fx in concernes[:10]
        )
        await send_alert(
            f"⏱️ <b>[Ev0] Auto-finish fixtures</b>\n\n"
            f"{len(concernes)} match(s) avec pari passés en <b>finished</b> (kickoff +2h dépassé) :\n"
            f"{names}"
            + (" ..." if len(concernes) > 10 else ""),
            channel="autopilot",
        )


# ── Job: Settlement Pipeline (every 30 min) ──────────────────────


async def job_settle_pipeline():
    """Every 30 min: WC events refresh → Bzzoiro status sync → auto-finish → sync match events → settle → WC stats."""
    logger.info("=== Settlement pipeline: start ===")

    # Refresh WC2026 BzzEvents from Bzzoiro API so status reflects finished matches.
    # This runs every 30 min (not every 6h like the full event sync) so WC match
    # stats are available within 30 min of a match ending, not up to 7h later.
    if settings.bzzoiro_api_key:
        try:
            from app.ingestion.bzzoiro.sync_events import sync_events
            from app.ingestion.bzzoiro.constants import INTERNATIONAL_LEAGUE_INTERNAL_IDS
            async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
                wc_internal_id = INTERNATIONAL_LEAGUE_INTERNAL_IDS["world_cup_2026"]
                await sync_events(
                    session, client,
                    league_internal_ids=[wc_internal_id],
                    days_back=3, days_forward=14,
                )
        except Exception as exc:
            logger.error("Settlement pipeline: WC events refresh failed: %s", exc, exc_info=True)

    from app.ingestion.bzzoiro.sync_fixture_status import sync_fixture_status_from_bzz
    try:
        async with async_session() as session:
            await sync_fixture_status_from_bzz(session)
    except Exception as exc:
        logger.error("Settlement pipeline: bzz status sync failed: %s", exc, exc_info=True)

    # Resolve placeholder team names (W73, 2E, …) → real names using freshly-synced BzzEvents.
    # Must run after sync_events so R16+ bzz_events already have the correct team_api_ids.
    try:
        async with async_session() as session:
            created, updated = await sync_fixtures_from_bzz(session)
        if created or updated:
            logger.info("Settlement pipeline: fixtures resolved created=%d updated=%d", created, updated)
    except Exception as exc:
        logger.error("Settlement pipeline: fixture name resolution failed: %s", exc, exc_info=True)

    await job_auto_finish_fixtures()
    await job_sync_match_events()
    await job_auto_settle()

    # Recompute bracket advancement probabilities after any newly finished match
    await job_sync_wc_bracket()

    # Sync WC2026 player stats for any match that just became finished
    try:
        from app.ingestion.wc2026.sync_wc_match_stats import sync_wc_match_stats
        async with async_session() as session:
            result = await sync_wc_match_stats(session)
        if result.synced > 0:
            logger.info("Settlement pipeline: WC stats synced=%d", result.synced)
        if result.errors:
            logger.warning("Settlement pipeline: WC stats errors=%s", result.errors)
    except Exception as exc:
        logger.error("Settlement pipeline: WC stats sync failed: %s", exc, exc_info=True)

    logger.info("=== Settlement pipeline: done ===")


# ── Job: Autopilot Re-optimize (Weekly) ──────────────────────────


async def job_autopilot_reoptimize():
    """Weekly: re-run Optuna optimization on current code with latest data.

    Updates agent weights with best hyperparams found.
    """
    from app.autopilot.autoresearch import run_optimization
    from app.backtest.simulator import simulate_historical

    try:
        async with async_session() as db:
            records = await simulate_historical(db)

        if len(records) < 300:
            logger.info("Not enough records for optimization (%d)", len(records))
            return

        result = run_optimization(records, n_trials=100)

        if "error" in result:
            logger.warning("Optimization failed: %s", result["error"])
            return

        logger.info(
            "Autopilot optimization: log_wealth=%.4f roi=%.2f%% dsr=%.3f (%d trials, %.1fs)",
            result.get("best_log_wealth", 0),
            result.get("best_roi", 0) * 100,
            result.get("dsr", 0),
            result.get("n_trials", 0),
            result.get("duration_s", 0),
        )

        # Retrain agent with best params and save
        best_params = result.get("best_params", {})
        if best_params:
            from app.autopilot.agent import LinearQAgent
            from app.autopilot.trainer import _save_agent, train_single_pass

            agent = LinearQAgent.from_params(best_params)
            value_records = sorted(
                [r for r in records if r.get("edge", 0) >= 0.05],
                key=lambda r: r["date"],
            )
            for _ in range(best_params.get("n_epochs", 3)):
                train_single_pass(
                    agent,
                    value_records,
                    l1_lambda=best_params.get("l1_lambda", 0),
                )
            _save_agent(agent)
            logger.info("Agent retrained and saved with optimized params")

        # Persist result to Redis for dashboard display
        from app.api.autopilot import _save_optimization_result
        _save_optimization_result(result)

    except Exception:
        logger.exception("job_autopilot_reoptimize failed")


# ── Odds Scheduler ────────────────────────────────────────────────────────────

_odds_scheduler = None  # initialized lazily


async def job_odds_scheduler_tick() -> None:
    """Adaptive odds scraper — fires Betclic + Unibet for fixtures due based on KO distance.

    After each scrape, immediately runs the recommendation pipeline on scraped fixtures:
    market xG recomputation, edge comparison, create/update/expire/resurrect recs.
    """
    global _odds_scheduler
    from app.ingestion.odds_scheduler import OddsScheduler
    if _odds_scheduler is None:
        _odds_scheduler = OddsScheduler()

    scraped_fixture_ids: list[int] = []
    async with async_session() as session:
        try:
            n, scraped_fixture_ids = await _odds_scheduler.tick(session)
            if n:
                logger.info("job_odds_scheduler_tick: scraped %d fixtures", n)
        except Exception as exc:
            logger.error("job_odds_scheduler_tick error: %s", exc, exc_info=True)
            return

    if not scraped_fixture_ids:
        return

    try:
        from app.services.recommendation_service import process_scraped_fixtures
        from app.strategy.selector import RecommendationFilter

        user_settings = await _load_user_settings()
        filter_config = RecommendationFilter(
            min_edge=float(user_settings.get("min_edge", settings.min_edge_threshold)),
            min_confidence=float(user_settings.get("min_confidence", 0.50)),
            min_odds=float(user_settings.get("min_odds", 1.3)),
            max_odds=float(user_settings.get("max_odds", 15.0)),
            leagues=_get_leagues(user_settings),
        )

        async with async_session() as session:
            rec_stats = await process_scraped_fixtures(
                scraped_fixture_ids, session, filter_config
            )

        if any(v > 0 for v in rec_stats.values()):
            logger.info(
                "Recommendations — created=%d resurrected=%d updated=%d expired=%d",
                rec_stats["created"],
                rec_stats["resurrected"],
                rec_stats["updated"],
                rec_stats["expired"],
            )
    except Exception as exc:
        logger.error(
            "job_odds_scheduler_tick: recommendation pipeline error: %s",
            exc,
            exc_info=True,
        )


# ── Bzzoiro Jobs ─────────────────────────────────────────────────


async def job_sync_bzzoiro_reference():
    """Daily at 02:00 UTC: sync Bzzoiro leagues and teams reference data."""
    logger.info("=== Starting Bzzoiro reference sync ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping reference sync")
        return
    try:
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            result_leagues = await sync_leagues(session, client)
            logger.info("Bzzoiro leagues synced: %s", result_leagues)
            result_teams = await sync_teams(session, client)
            logger.info("Bzzoiro teams synced: %s", result_teams)
    except Exception as exc:
        logger.error("Error in Bzzoiro reference sync: %s", exc, exc_info=True)
    logger.info("=== Bzzoiro reference sync complete ===")


async def job_sync_bzzoiro_players():
    """Daily at 03:00 UTC: sync Bzzoiro player roster data."""
    logger.info("=== Starting Bzzoiro players sync ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping players sync")
        return
    try:
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            result = await sync_players(session, client)
            logger.info("Bzzoiro players synced: %s", result)
    except Exception as exc:
        logger.error("Error in Bzzoiro players sync: %s", exc, exc_info=True)
    logger.info("=== Bzzoiro players sync complete ===")


async def job_aggregate_season_stats():
    """Daily at 04:00 UTC: aggregate per-match stats into season totals."""
    logger.info("=== Starting Bzzoiro season stats aggregation ===")
    try:
        async with async_session() as session:
            result = await aggregate_all_leagues(session)
            logger.info("Bzzoiro season aggregation: %s", result)
    except Exception as exc:
        logger.error("Error in Bzzoiro season stats aggregation: %s", exc, exc_info=True)
    logger.info("=== Bzzoiro season stats aggregation complete ===")


async def job_sync_bzzoiro_events(
    league_internal_ids: list[int] | None = None,
    days_back: int = 3,
    days_forward: int = 30,
):
    """Every 6h: sync Bzzoiro match events — 3 days back, 30 days forward.

    Périmètre par défaut : TOUT le calendrier (`SYNCED_COMPETITION_IDS`).
    Avant le 24/11/2026 seuls les 6 championnats historiques et les sélections
    étaient relus ici ; les autres compétitions ne l'étaient qu'une fois par
    jour, donc scores, reports et changements d'horaire arrivaient avec
    jusqu'à 24 h de retard. `league_internal_ids` restreint le passage (régime
    d'approche : seulement les compétitions qui jouent).
    """
    logger.info("=== Starting Bzzoiro events sync ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping events sync")
        return
    try:
        from app.services.competitions import SYNCED_COMPETITION_IDS

        # Compétitions historiques d'abord : si le quota Bzzoiro s'épuise en
        # cours de passage, ce sont elles qui auront été relues.
        ligues = sorted(
            SYNCED_COMPETITION_IDS if league_internal_ids is None else league_internal_ids,
            key=lambda c: (c not in _COMPETITIONS_APPROCHE_10_MIN, c),
        )
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            result = await sync_events(
                session, client, days_back=days_back, days_forward=days_forward,
                league_internal_ids=ligues,
            )
            logger.info("Bzzoiro events synced: %s (%d compétitions)", result, len(ligues))
    except Exception as exc:
        logger.error("Error in Bzzoiro events sync: %s", exc, exc_info=True)

    # Sync fixture dates/status from BzzEvent
    try:
        from app.ingestion.bzzoiro.sync_fixture_status import sync_fixture_status_from_bzz
        async with async_session() as session:
            n = await sync_fixture_status_from_bzz(session)
            logger.info("Fixture status sync from BzzEvent: %d updated", n)
    except Exception as exc:
        logger.error("Error in fixture status sync from BzzEvent: %s", exc, exc_info=True)

    # Controle de coherence : les autres garde-fous demandent tous "est-ce que
    # les donnees arrivent encore ?". Celui-ci demande "est-ce que ce qui est
    # arrive tient debout ?". Le 07/09/2026, 126 matchs de C1 perimes ont
    # coexiste avec les 18 vrais sans qu'aucune alerte ne parte : ils
    # AUGMENTAIENT le nombre de cotes et de recommandations, donc tous les
    # indicateurs de vitalite etaient au vert.
    try:
        from app.alerts import send_alert
        from app.models.bzzoiro import BzzEvent
        from app.models.fixtures import Fixture
        from app.services.coherence_calendrier import (
            MatchAControler,
            MatchRange,
            competition_mal_rangee,
            controler,
            resumer,
        )

        async with async_session() as session:
            lignes = (await session.execute(
                select(
                    BzzEvent.api_id,
                    BzzEvent.league_api_id,
                    BzzEvent.home_team_api_id,
                    BzzEvent.away_team_api_id,
                    BzzEvent.event_date,
                ).where(
                    BzzEvent.event_date >= datetime.now(UTC),
                    BzzEvent.league_api_id.in_(
                        TARGET_LEAGUE_INTERNAL_ID_LIST + INTERNATIONAL_LEAGUE_INTERNAL_ID_LIST
                    ),
                )
            )).all()
            # Justesse de la competition : tous les matchs a venir issus de
            # Bzzoiro, SANS restreindre aux competitions synchronisees (on
            # cherche justement ceux ranges hors de leur vraie competition).
            rangees = (await session.execute(
                select(
                    Fixture.id,
                    Fixture.league,
                    Fixture.competition_api_id,
                    BzzEvent.league_api_id,
                )
                .outerjoin(
                    BzzEvent,
                    Fixture.external_id == func.concat("bzz_", BzzEvent.api_id),
                )
                .where(
                    Fixture.kickoff_utc >= datetime.now(UTC),
                    Fixture.external_id.like("bzz\\_%", escape="\\"),
                )
            )).all()

        violations = controler([
            MatchAControler(
                identifiant=api_id,
                competition=league,
                equipe_domicile=dom,
                equipe_exterieur=ext,
                coup_denvoi=quand,
            )
            for api_id, league, dom, ext, quand in lignes
            if quand is not None
        ])
        violations = violations + competition_mal_rangee([
            MatchRange(
                identifiant=fid,
                league=league,
                competition_api_id=comp,
                competition_source=source,
            )
            for fid, league, comp, source in rangees
        ])
        if violations:
            message = resumer(violations)
            logger.error("Coherence calendrier: %s", message)
            await send_alert(message, channel="incidents")
        else:
            logger.info("Coherence calendrier: %d matchs a venir, rien a signaler", len(lignes))
    except Exception as exc:
        logger.error("Controle de coherence du calendrier en echec: %s", exc, exc_info=True)

    logger.info("=== Bzzoiro events sync complete ===")


async def job_sync_bzzoiro_events_full_season():
    """Weekly: full-season event refresh to catch any gaps."""
    logger.info("=== Starting Bzzoiro full-season events sync ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping full-season events sync")
        return
    try:
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            result = await sync_events(session, client, full_season=True)
            logger.info("Bzzoiro full-season events synced: %s", result)
    except Exception as exc:
        logger.error("Error in Bzzoiro full-season events sync: %s", exc, exc_info=True)
    logger.info("=== Bzzoiro full-season events sync complete ===")


async def job_sync_bzzoiro_player_stats():
    """Every 6h (offset 1h from events): sync per-match player stats — 14 days back."""
    logger.info("=== Starting Bzzoiro player stats sync ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping player stats sync")
        return
    try:
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            result = await sync_player_stats(session, client, days_back=14)
            logger.info("Bzzoiro player stats synced: %s", result)
    except Exception as exc:
        logger.error("Error in Bzzoiro player stats sync: %s", exc, exc_info=True)
    logger.info("=== Bzzoiro player stats sync complete ===")


async def job_sync_bzzoiro_player_stats_full_season():
    """Weekly: full-season player stats refresh to catch any gaps."""
    logger.info("=== Starting Bzzoiro full-season player stats sync ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping full-season player stats sync")
        return
    try:
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            result = await sync_player_stats(session, client, full_season=True)
            logger.info("Bzzoiro full-season player stats synced: %s", result)
    except Exception as exc:
        logger.error("Error in Bzzoiro full-season player stats sync: %s", exc, exc_info=True)
    logger.info("=== Bzzoiro full-season player stats sync complete ===")


async def job_sync_referentiel_expansion():
    """Daily at 05:15 UTC: etend le referentiel Joueurs (bzz_events,
    canonical_teams) aux ligues d'expansion du registre — celles que
    `job_sync_bzzoiro_events` ne couvre pas deja (big-5 + Champions League
    via `TARGET_LEAGUE_INTERNAL_ID_LIST`, international via
    `INTERNATIONAL_LEAGUE_INTERNAL_ID_LIST`). Voir `expansion_league_ids()`
    pour le calcul exact du perimetre (45 competitions au moment ou ceci est
    ecrit).

    Volontairement un job SEPARE de `job_sync_bzzoiro_events`, jamais fusionne
    avec lui : ce dernier lance aussi le controle de coherence du calendrier,
    qui envoie des alertes Telegram "incidents" sur le calendrier PARIS
    (big-5 + international, celui du calculateur). Faire passer les 45 ligues
    d'expansion par ce controle inonderait ces alertes avec des competitions
    que le calculateur ne tarife jamais — ce job n'appelle donc que
    `sync_events()` directement, jamais ce controle ni `send_alert`.

    Ordre : `sync_events()` d'abord — interroge l'API Bzzoiro et ecrit les
    `bzz_events` de ces ligues en base, ceux dont `check_coverage()` a besoin
    en dernier (`events_synced`, matchs `finished`). `rebuild()` et
    `attach_european()` n'interrogent PAS `bzz_events` : ils rappellent
    l'API Bzzoiro directement via `enumerer_engages()` (meme source que
    `sync_events()`, mais jamais la table locale) pour resegmenter
    `canonical_teams`. L'ordre sync_events -> rebuild est donc une
    convention de coherence (les deux passes voient la meme fenetre de
    matchs), pas une dependance de lecture. `check_coverage()` ferme la
    chaine pour voir a la fois ce que `rebuild`/`attach_european` viennent
    d'ecrire dans `canonical_teams` et ce que `sync_events` vient d'ecrire
    dans `bzz_events`.

    Scope CRITIQUE : `rebuild()` est appele avec `league_ids` restreint a
    l'intersection de `expansion_league_ids()` et des championnats
    domestiques stricts (`EFFECTIFS_STRICTS`) — jamais `league_ids=None`.
    Un appel non scope reconstruirait TOUT `EFFECTIFS_STRICTS` (29
    championnats, big-5 inclus) en tout-ou-rien : un seul hoquet d'API sur
    une quelconque des ~45 ligues d'expansion ferait alors echouer aussi la
    resegmentation big-5/C1 — le referentiel que consulte le pipeline paris.
    Avec le scope, big-5/C1 ne sont JAMAIS retouches par ce job quotidien
    (ils restent segmentes par leur propre passage, non planifie ici — voir
    l'orchestrateur one-shot `build_full_referentiel.py` pour un rebuild
    complet). `check_coverage()` est de meme scope a `expansion_league_ids()`
    pour que le perimetre controle corresponde au perimetre annonce (45),
    pas aux ~55 de `PLAYER_STATS_LEAGUE_IDS`.

    `job_sync_bzzoiro_player_stats` (6h) et `job_aggregate_season_stats`
    (04:00 UTC) couvrent deja ces ligues via `PLAYER_STATS_LEAGUE_IDS`
    (sur-ensemble du perimetre d'expansion) a leur propre cadence — on ne
    les rappelle pas ici, leur PROCHAIN passage suffit a transformer les
    evenements fraichement synchronises en stats/agregats : tout est
    idempotent (upsert on-conflict / resegmentation complete), donc un
    passage partiel un jour est simplement rattrape le lendemain.
    """
    logger.info("=== Starting expansion referentiel sync ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping expansion referentiel sync")
        return
    try:
        league_ids = expansion_league_ids()
        # Intersection avec EFFECTIFS_STRICTS : seuls les championnats
        # domestiques round_robin de l'expansion segmentent un championnat.
        # Passer ce sous-ensemble a `rebuild()` (jamais `league_ids=None`)
        # isole la resegmentation big-5/C1 de la fiabilite des ligues
        # d'expansion — voir la docstring ci-dessus.
        domestic_scope = [lid for lid in league_ids if lid in EFFECTIFS_STRICTS]
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            events_count = await sync_events(
                session,
                client,
                days_back=3,
                days_forward=30,
                league_internal_ids=league_ids,
            )
            logger.info(
                "Expansion events synced: %s (%d ligues)", events_count, len(league_ids)
            )

            # Un championnat douteux (effectif hors norme) n'est pas reecrit
            # et n'empeche plus ni les autres ni les rattachements suivants.
            ecarts: dict[int, str] = {}
            try:
                comptes = await rebuild(session, client, league_ids=domestic_scope, ecarts=ecarts)
                logger.info("Referentiel reconstruit (expansion): %s", comptes)
            except SegmentationError as exc:
                await session.rollback()
                logger.error("Referentiel (expansion) : aucun championnat reecrit — %s", exc)
            if ecarts:
                from app.alerts import send_alert

                lignes = "\n".join(
                    f"• {LEAGUE_REGISTRY[lid].name} ({lid}) : {motif}" for lid, motif in sorted(ecarts.items())
                )
                await send_alert(
                    "⚠️ Référentiel clubs : championnats non mis à jour (clubs d'hier conservés)\n" + lignes,
                    channel="incidents",
                )

            rattaches = await attach_european(session, client)
            logger.info("Rattachement UEFA (expansion): %s", rattaches)

            # Championnats hors Europe et féminins : rattachement par
            # identifiant Bzzoiro uniquement (voir attach_league_clubs).
            hors_strict = await attach_league_clubs(session, client)
            logger.info("Rattachement championnats non stricts (expansion): %s", hors_strict)

            reports = await check_coverage(session, league_ids=league_ids)
            resume = {
                statut: sum(1 for r in reports if r.status == statut)
                for statut in ("ok", "partial", "failed")
            }
            logger.info("Controle de completude (expansion): %s", resume)
            for report in reports:
                if report.status != "ok":
                    logger.warning(
                        "coverage ligue %d (%s, statut=%s): clubs_total=%s "
                        "clubs_incomplets=%s joueurs_sans_stats=%s",
                        report.league_api_id, report.season, report.status,
                        report.clubs_total, report.clubs_incomplets,
                        report.joueurs_sans_stats,
                    )
    except Exception as exc:
        logger.error("Error in expansion referentiel sync: %s", exc, exc_info=True)
    logger.info("=== Expansion referentiel sync complete ===")


async def job_sync_bzzoiro_predictions():
    """Daily at 07:00 UTC: sync Bzzoiro match predictions."""
    logger.info("=== Starting Bzzoiro predictions sync ===")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping predictions sync")
        return
    try:
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            result = await sync_predictions(session, client)
            logger.info("Bzzoiro predictions synced: %s", result)
    except Exception as exc:
        logger.error("Error in Bzzoiro predictions sync: %s", exc, exc_info=True)
    logger.info("=== Bzzoiro predictions sync complete ===")


async def job_sync_bzzoiro_odds() -> None:
    """Sync Pinnacle odds from Bzzoiro into match_odds_snapshots."""
    logger.info("job_sync_bzzoiro_odds: start")
    try:
        async with async_session() as session:
            async with BzzoiroClient(settings.bzzoiro_api_key) as client:
                count = await sync_bzzoiro_odds(session, client, bookmakers=["pinnacle"])
        logger.info("job_sync_bzzoiro_odds: %d rows upserted", count)
    except Exception as exc:
        logger.exception("job_sync_bzzoiro_odds failed: %s", exc)


async def has_imminent_kickoff(session, heures: int = 3) -> bool:
    """Vrai si au moins un match commence dans les prochaines heures."""
    from app.models.fixtures import Fixture

    maintenant = datetime.now(UTC)
    result = await session.execute(
        select(func.count())
        .select_from(Fixture)
        .where(
            Fixture.kickoff_utc > maintenant,
            Fixture.kickoff_utc <= maintenant + timedelta(hours=heures),
        )
    )
    return (result.scalar() or 0) > 0


# Régime d'approche : compétitions dont un match démarre ou se joue dans cette
# fenêtre autour de maintenant.
_APPROCHE_AVANT = timedelta(hours=3)
_APPROCHE_APRES = timedelta(hours=3)


# Compétitions relues en premier : celles dont le calculateur lit les compos
# officielles, plus les coupes d'Europe.
_COMPETITIONS_APPROCHE_10_MIN: frozenset[int] = frozenset(
    TARGET_LEAGUE_INTERNAL_ID_LIST + INTERNATIONAL_LEAGUE_INTERNAL_ID_LIST + [8, 83]
)


async def competitions_en_approche(session) -> list[int]:
    """Compétitions qui ont un match proche du coup d'envoi ou en cours."""
    from app.models.fixtures import Fixture

    maintenant = datetime.now(UTC)
    result = await session.execute(
        select(Fixture.competition_api_id)
        .where(
            Fixture.competition_api_id.isnot(None),
            Fixture.kickoff_utc > maintenant - _APPROCHE_APRES,
            Fixture.kickoff_utc <= maintenant + _APPROCHE_AVANT,
            Fixture.status.notin_(["finished", "cancelled", "postponed"]),
        )
        .distinct()
    )
    return sorted(c for c in result.scalars().all() if isinstance(c, int))


async def job_sync_bzzoiro_events_approche() -> None:
    """Toutes les 10 min : rafraichit les evenements quand un coup d'envoi approche.

    Les compos vivent dans bzz_events.lineups, alimente par le sync des
    evenements. Bzzoiro les publie environ 1 h avant le coup d'envoi : a la
    cadence normale de 6 h, elles arrivent souvent apres le match.

    Le job ne fait rien tant qu'aucun match n'est proche, ce qui laisse la
    cadence normale seule active la plupart du temps.
    """
    if not settings.bzzoiro_api_key:
        return
    try:
        async with async_session() as session:
            ligues = await competitions_en_approche(session)
        if not ligues:
            return
        # Seulement les compétitions qui jouent, sur 3 jours : avec tout
        # l'Atlas au calendrier il y a presque toujours un match proche, et
        # relire 90 compétitions sur 30 jours toutes les 10 min serait absurde.
        logger.info(
            "Coup d'envoi proche ou match en cours — rafraichissement de %d compétition(s)",
            len(ligues),
        )
        await job_sync_bzzoiro_events(ligues, days_back=1, days_forward=2)
    except Exception as exc:
        logger.error("Echec du rafraichissement d'approche : %s", exc, exc_info=True)


async def job_sync_compos_avant_match() -> None:
    """Toutes les 5 min : suit les compos des matchs a venir.

    Bzzoiro publie une compo probable un a deux jours avant, puis l'officielle
    peu avant le coup d'envoi. Une requete par heure, puis a chaque passage
    dans les 90 dernieres minutes : voir doit_interroger.
    """
    if not settings.bzzoiro_api_key:
        return
    try:
        async with async_session() as session, BzzoiroClient(
            settings.bzzoiro_api_key
        ) as client:
            await sync_avant_match(session, client)
    except Exception as exc:
        logger.error("Echec du suivi des compos : %s", exc, exc_info=True)


async def job_sync_donnees_apres_match() -> None:
    """Toutes les heures : tirs, statistiques et compos des matchs termines.

    Ces donnees sont definitives : un match traite ne l'est qu'une fois. Les
    tirs et la compo forment deux files independantes — un match dont les tirs
    sont pris peut rester en attente de sa compo.

    Le rattrapage des compos porte sur 9 012 matchs et avance par lots de 200
    a l'heure, soit environ deux jours. Aucun script separe : la file se vide
    d'elle-meme, et un match sans compo chez Bzzoiro en sort definitivement.

    La compo brute n'est pas exploitable telle quelle : sur 1 468 matchs,
    Bzzoiro ne donne qu'un nom abrege sans identifiant. La resolution suit
    donc immediatement la recuperation, et n'appelle aucune API -- elle
    rapproche dans le seul vivier des joueurs ayant joue ce match.
    """
    if not settings.bzzoiro_api_key:
        return
    try:
        async with async_session() as session, BzzoiroClient(
            settings.bzzoiro_api_key
        ) as client:
            await sync_apres_match(session, client)
    except Exception as exc:
        logger.error("Echec des donnees d'apres match : %s", exc, exc_info=True)

    # xG du match, tous championnats (la liste v2 ne le porte plus). File a
    # part : un echec de la fiche match ne doit pas priver les autres ligues.
    try:
        async with async_session() as session, BzzoiroClient(
            settings.bzzoiro_api_key
        ) as client:
            await sync_xg_apres_match(session, client)
    except Exception as exc:
        logger.error("Echec de l'xG d'apres match : %s", exc, exc_info=True)

    # Controle des compos officielles contre le onze reellement aligne : une
    # erreur part en alerte Telegram, personne n'a a verifier a la main.
    try:
        from app.ingestion.bzzoiro.audit_compos import auditer_compos_officielles

        async with async_session() as session:
            await auditer_compos_officielles(session)
    except Exception as exc:
        logger.error("Echec du controle des compos officielles : %s", exc, exc_info=True)

    # Resolution a part : une panne de l'API Bzzoiro ne doit pas empecher de
    # resoudre les compos deja recuperees, qui ne demandent que la base.
    try:
        async with async_session() as session:
            await resoudre_compos(session)
    except Exception as exc:
        logger.error("Echec de la resolution des compos : %s", exc, exc_info=True)


async def job_sync_bzzoiro_lineups() -> None:
    """Sync lineups from bzz_events JSONB into TeamLineup."""
    logger.info("job_sync_bzzoiro_lineups: start")
    try:
        async with async_session() as session:
            count = await sync_bzzoiro_lineups(session)
        logger.info("job_sync_bzzoiro_lineups: %d lineups written", count)
    except Exception as exc:
        logger.exception("job_sync_bzzoiro_lineups failed: %s", exc)


# ── WC2026 Match Stats Job ───────────────────────────────────────


async def job_sync_fixture_status() -> None:
    """Every hour: sync fixture status and scores from BzzEvent."""
    try:
        from app.ingestion.bzzoiro.sync_fixture_status import sync_fixture_status_from_bzz
        async with async_session() as session:
            updated = await sync_fixture_status_from_bzz(session)
        if updated:
            logger.info("job_sync_fixture_status: %d fixtures updated", updated)
        # Suivi du quota Bzzoiro (7 500 appels par jour) : qui consomme quoi.
        from app.ingestion.bzzoiro.client import calls_today

        appels = calls_today()
        if appels:
            logger.info(
                "Bzzoiro : %d appels depuis minuit UTC (ou le démarrage) — %s",
                sum(appels.values()), dict(sorted(appels.items(), key=lambda kv: -kv[1])[:8]),
            )
    except Exception as exc:
        logger.exception("job_sync_fixture_status failed: %s", exc)


async def job_sync_wc_match_stats() -> None:
    """Every hour: fetch player stats for finished WC2026 matches that have none yet."""
    logger.info("job_sync_wc_match_stats: start")
    try:
        from app.ingestion.wc2026.sync_wc_match_stats import sync_wc_match_stats
        async with async_session() as session:
            result = await sync_wc_match_stats(session)
        if result.synced or result.errors:
            logger.info(
                "job_sync_wc_match_stats: synced=%d errors=%d",
                result.synced, len(result.errors),
            )
            for err in result.errors:
                logger.warning("job_sync_wc_match_stats error: %s", err)
    except Exception as exc:
        logger.exception("job_sync_wc_match_stats failed: %s", exc)


async def job_sync_wc_bracket() -> None:
    """Every hour: recompute WC2026 team advancement probabilities via ELO + Monte Carlo, then reprice players."""
    logger.info("job_sync_wc_bracket: start")
    try:
        from app.pricing.wc2026_bracket import compute_wc_advancement
        from app.models.wc2026_advancement import WC2026TeamAdvancement
        async with async_session() as session:
            rows = await compute_wc_advancement(session)
            if not rows:
                logger.warning("job_sync_wc_bracket: no rows computed — skipping truncate")
                return
            await session.execute(text("TRUNCATE TABLE wc2026_team_advancement RESTART IDENTITY"))
            for row in rows:
                session.add(WC2026TeamAdvancement(**row))
            await session.commit()
        logger.info("job_sync_wc_bracket: %d nations computed", len(rows))
    except Exception as exc:
        logger.exception("job_sync_wc_bracket failed: %s", exc)
        return

    try:
        from app.pricing.wc2026_tournament import compute_tournament_pricing
        from app.models.wc2026_pricing import WC2026PlayerPricing
        async with async_session() as session:
            pricing_rows = await compute_tournament_pricing(session)
            await session.execute(text("TRUNCATE TABLE wc2026_player_pricing RESTART IDENTITY"))
            for row in pricing_rows:
                session.add(WC2026PlayerPricing(**row))
            await session.commit()
        logger.info("job_sync_wc_bracket: %d players repriced", len(pricing_rows))
    except Exception as exc:
        logger.exception("job_sync_wc_bracket: player repricing failed: %s", exc)

    # Backtest: nettoyer les prédictions placeholders, puis snapshot + résultats
    try:
        from app.api.wc2026_stats import (
            _cleanup_placeholder_predictions,
            _snapshot_ko_predictions,
            _update_ko_results,
        )
        async with async_session() as session:
            deleted = await _cleanup_placeholder_predictions(session)
            created = await _snapshot_ko_predictions(session)
            updated = await _update_ko_results(session)
        if deleted or created or updated:
            logger.info(
                "ko_predictions: %d placeholders supprimés, %d snapshots, %d résultats",
                deleted, created, updated,
            )
    except Exception as exc:
        logger.exception("ko_predictions failed: %s", exc)


# ── WC2026 Outrights Job ──────────────────────────────────────────


async def job_sync_wc_squads() -> None:
    """Sync WC2026 official squad call-ups from Bzzoiro."""
    logger.info("job_sync_wc_squads: start")
    if not settings.bzzoiro_api_key:
        logger.warning("BZZOIRO_API_KEY not configured, skipping WC squads sync")
        return
    try:
        async with async_session() as session, BzzoiroClient(settings.bzzoiro_api_key) as client:
            total = await sync_wc_squads(session, client)
        logger.info("job_sync_wc_squads: %d rows upserted", total)
    except Exception as exc:
        logger.exception("job_sync_wc_squads failed: %s", exc)


# ── Transfermarkt Squad Sync Job ─────────────────────────────────


def _run_sync_squads_blocking(
    clubs: list[CanonicalTeam], mode: str
) -> tuple[SquadSyncRun, dict[int, str]]:
    """Runs `sync_squads` to completion on its own event loop, inside the
    worker thread this function is dispatched to via `asyncio.to_thread`.

    `TransfermarktClient` is a SYNCHRONOUS client (`httpx.Client`, and its
    rate-limiting/retry backoff uses `time.sleep`, not `asyncio.sleep`) —
    `fetch_club_squad` is declared `async def` but never actually yields
    control while it waits on the network/rate-limit, so calling
    `sync_squads` directly on the worker's shared event loop would stall
    EVERY other scheduled job (odds ticks every 60s, the 30-min settlement
    pipeline, ...) for the full duration of the scrape — dozens of clubs at
    >= 2s/request plus retries, easily several minutes.

    `asyncio.to_thread` moves that blocking work to a separate OS thread:
    CPython releases the GIL during `time.sleep` and socket I/O, so the
    worker's main event loop keeps servicing every other job normally while
    this thread runs.

    We deliberately do NOT reuse the caller's `AsyncSession` (or its event
    loop) for the actual scrape+write: asyncpg connections are bound to the
    event loop that created them, so handing one across threads/loops would
    corrupt it. Crucially, this also rules out the module-level `async_session`
    / `engine` from `app.db` — even though we open a *fresh* session from it,
    that sessionmaker is bound to the ONE shared `engine`/connection pool used
    by the worker's main event loop for every other job (odds, settlement,
    ...). `asyncio.run(_run())` below spins up a brand-new event loop inside
    this thread; if `_run()` checked out a connection from the shared pool,
    that connection would be a `Future` created on the main loop being awaited
    from this thread's loop -> `RuntimeError: Future attached to a different
    loop`, AND it would corrupt the shared pool out from under the other jobs
    still running on the main loop.

    Instead this function creates its OWN dedicated `AsyncEngine` (own
    connection(s), own sessionmaker), using `NullPool` so no connection is
    ever pooled/reused across `asyncio.run()` calls, and disposes it before
    returning. `clubs` is only ever read here (`.id` / `.transfermarkt_club_id`
    / `.bzz_team_id`, already loaded in memory by the caller) and never
    re-attached to a session — the same read-only contract `sync_squads`
    already relies on in `test_sync_squads.py` — so passing already-loaded
    ORM instances across the thread boundary is safe.
    """

    async def _run() -> tuple[SquadSyncRun, dict[int, str]]:
        client = TransfermarktClient()
        eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with sm() as session:
                return await sync_squads(session, client, clubs, mode=mode)
        finally:
            client.close()
            await eng.dispose()

    return asyncio.run(_run())


def _run_career_import_blocking(limit: int):
    """Lance un lot d'import carriere dans un thread dedie.

    Meme contrainte que `_run_sync_squads_blocking` — voir sa docstring pour le
    detail : `TransfermarktClient` est synchrone et s'impose 2 s entre chaque
    requete, donc l'appeler sur la boucle du worker gelerait les cotes (toutes
    les 60 s) et le pipeline de reglement pendant toute la duree du lot.

    Un lot de 120 joueurs a trois a quatre requetes chacun represente une
    vingtaine de minutes : c'est precisement ce qu'il ne faut pas tenir sur la
    boucle principale.
    """

    async def _run():
        from app.ingestion.career_import import run_career_import

        client = TransfermarktClient()
        eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with sm() as session:
                return await run_career_import(session, client, limit=limit)
        finally:
            client.close()
            await eng.dispose()

    return asyncio.run(_run())


async def job_import_careers() -> None:
    """Importe les carrieres manquantes, un lot par nuit.

    La carriere est le socle du pricing joueur : sans elle, un joueur est cote
    sur les quelques matchs de sa saison en cours. L'import n'avait tourne que
    les 29 et 30 juillet 2026, a la main — tout joueur arrive depuis (transferts
    de fin de mercato, promus, jeunes qui percent) est reste sans socle.

    Le lot est borne : Transfermarkt s'accommode mal d'un scrape continu, et le
    rattrapage initial se fait de toute facon a la main, en une passe.
    """
    from app.alerts import send_alert

    try:
        run = await asyncio.to_thread(_run_career_import_blocking, settings.career_batch_limit)
    except Exception as exc:
        logger.exception("Import carriere : le lot a echoue — %s", exc)
        await send_alert(
            f"⚠️ Import carrière : le lot nocturne a échoué\n<code>{exc}</code>",
            channel="incidents",
        )
        return

    if run.candidates == 0:
        logger.info("Import carriere : rien a traiter, tous les joueurs cotes ont une carriere.")
        return

    logger.info(
        "Import carriere : %d/%d importes, %d non resolus, %d erreurs.",
        run.imported, run.attempted, run.unmatched, run.errors,
    )

    # On ne notifie que ce qui demande un regard : un lot entierement propre
    # n'a pas besoin d'un message par nuit.
    if run.status != "ok":
        apercu = ", ".join(run.unmatched_names[:5])
        suite = f" (+{len(run.unmatched_names) - 5})" if len(run.unmatched_names) > 5 else ""
        await send_alert(
            f"📇 <b>Import carrière</b> — {run.imported} importés sur {run.attempted}\n"
            f"{run.unmatched} non résolus, {run.errors} erreurs réseau\n"
            f"<i>{apercu}{suite}</i>",
            channel="incidents",
        )


def _run_seed_tm_ids_wikidata_blocking() -> dict[str, int]:
    """Lance le seed Wikidata (jalon 3/5) dans un thread dedie.

    `fetch_wikidata_players` pagine ~221k lignes sur l'endpoint SPARQL public
    (reseau, plusieurs minutes) : meme contrainte que
    `_run_career_import_blocking` — ne jamais tenir la boucle du worker
    pendant une requete longue qui gelerait les cotes et le reglement.

    N'appelle JAMAIS Transfermarkt : seul `query.wikidata.org` est tape ici.
    """

    async def _run() -> dict[str, int]:
        from app.ingestion.wikidata_tm_id import fetch_wikidata_players, match_and_store

        eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        try:
            rows = await fetch_wikidata_players()
            async with sm() as session:
                return await match_and_store(session, rows)
        finally:
            await eng.dispose()

    return asyncio.run(_run())


async def job_seed_tm_ids_wikidata() -> None:
    """Hebdomadaire : seed Wikidata pour `player_tm_ids` (jalon 3/5).

    Alimente le chemin rapide de l'import carriere (Task 4/5) en `tm_id`
    gratuits et non rate-limites, sans jamais toucher Transfermarkt — seule
    `fetch_wikidata_players` (SPARQL) est appelee. Hebdomadaire car le jeu
    Wikidata (~221k lignes) bouge peu d'une semaine a l'autre ; journalier
    serait un cout reseau sans benefice proportionnel.
    """
    from app.alerts import send_alert

    try:
        stats = await asyncio.to_thread(_run_seed_tm_ids_wikidata_blocking)
    except Exception as exc:
        logger.exception("Seed Wikidata tm_id : le run a echoue — %s", exc)
        await send_alert(
            f"⚠️ Seed Wikidata tm_id : le run hebdomadaire a échoué\n<code>{exc}</code>",
            channel="incidents",
        )
        return

    logger.info(
        "Seed Wikidata tm_id : %d apparies, %d sans dob, %d ambigus, %d deja source=squad.",
        stats.get("matched", 0),
        stats.get("skipped_no_dob", 0),
        stats.get("skipped_ambiguous", 0),
        stats.get("skipped_squad_exists", 0),
    )


def _run_national_tm_ids_blocking():
    """Récolte hebdomadaire des tm_id via les listes des sélections, dans un
    thread dédié (client HTTP synchrone, engine NullPool) — même contrainte
    que `_run_sync_squads_blocking`."""

    async def _run():
        from app.ingestion.transfermarkt.national_teams import harvest_national_tm_ids

        client = TransfermarktClient()
        eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with sm() as session:
                return await harvest_national_tm_ids(session, client, datetime.now(UTC).date())
        finally:
            client.close()
            await eng.dispose()

    return asyncio.run(_run())


def _run_portal_careers_blocking():
    """Import des carrières du portail CSV (voir `portal_careers.py`), dans un
    thread dédié (client HTTP synchrone, engine NullPool)."""

    async def _run():
        import httpx

        from app.ingestion.transfermarkt.portal_careers import import_portal_careers

        eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        try:
            with httpx.Client(timeout=120, follow_redirects=True) as http:
                async with sm() as session:
                    return await import_portal_careers(session, http, datetime.now(UTC).date())
        finally:
            await eng.dispose()

    return asyncio.run(_run())


def _run_atlas_universe_blocking():
    """Univers Atlas (voir `atlas_universe.py`) dans un thread dédié :
    annuaire Bzzoiro complet + effectifs du portail -> clubs, sélections,
    championnats et joueurs, sans doublon."""

    async def _run():
        import httpx

        from app.ingestion.atlas_universe import build_universe, fetch_all_bzz_players, fetch_portal_rosters
        from app.services.season_service import current_season

        eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with BzzoiroClient(settings.bzzoiro_api_key) as client:
                bzz_rows = await fetch_all_bzz_players(client)
            with httpx.Client(timeout=120, follow_redirects=True) as http:
                portal = fetch_portal_rosters(http)
            async with sm() as session:
                season = await current_season(session)
                return await build_universe(
                    session, bzz_rows=bzz_rows, portal=portal, season=season,
                    today=datetime.now(UTC).date(),
                )
        finally:
            await eng.dispose()

    return asyncio.run(_run())


async def job_atlas_universe() -> None:
    """Lundi : tous les clubs, sélections, championnats et joueurs connus
    (Bzzoiro complet + portail CSV), rattachés sans doublon."""
    from app.alerts import send_alert

    try:
        report = await asyncio.to_thread(_run_atlas_universe_blocking)
    except Exception as exc:
        logger.exception("Univers Atlas : le run a échoué — %s", exc)
        await send_alert(f"⚠️ Univers Atlas : la construction a échoué\n<code>{exc}</code>", channel="incidents")
        return
    logger.info("Univers Atlas : %s", report)
    if report.countries_unknown:
        logger.warning("Univers Atlas : pays inconnus %s", dict(report.countries_unknown.most_common(20)))


async def job_portal_careers() -> None:
    """Mardi et vendredi : carrières depuis le portail CSV public.

    Crée la carrière des joueurs qui n'en ont pas encore et rafraîchit la
    saison en cours des autres. Le portail se met à jour chaque lundi (campagne
    étalée sur plusieurs jours) ; notre collecte Transfermarkt reste le
    secours pour les joueurs qu'il ne couvre pas.
    """
    from app.alerts import send_alert

    try:
        report = await asyncio.to_thread(_run_portal_careers_blocking)
    except Exception as exc:
        logger.exception("Portail carrières : le run a échoué — %s", exc)
        await send_alert(
            f"⚠️ Portail carrières : l'import a échoué\n<code>{exc}</code>",
            channel="incidents",
        )
        return

    logger.info(
        "Portail carrières : %d/%d championnats lus, %d carrières créées (%d lignes), "
        "%d joueurs rafraîchis (%d lignes) ; illisibles : %s",
        report.leagues_read,
        report.leagues_listed,
        report.careers_created,
        report.rows_created,
        report.players_refreshed,
        report.rows_refreshed,
        report.leagues_failed,
    )
    if not report.leagues_listed or len(report.leagues_failed) > report.leagues_listed // 2:
        await send_alert(
            f"⚠️ Portail carrières : {len(report.leagues_failed)}/{report.leagues_listed} championnats "
            "illisibles (portail déplacé, format changé ou empreintes invalides ?)",
            channel="incidents",
        )


async def job_national_tm_ids() -> None:
    """Hebdomadaire : tm_id des joueurs convoqués en sélection.

    Les listes changent à chaque rassemblement ; écrit uniquement
    `player_tm_ids` (jamais le club d'un joueur, jamais de
    `transfermarkt_club_id` sur une sélection — voir `national_teams.py`).
    """
    from app.alerts import send_alert

    try:
        report = await asyncio.to_thread(_run_national_tm_ids_blocking)
    except Exception as exc:
        logger.exception("Sélections tm_id : le run a échoué — %s", exc)
        await send_alert(
            f"⚠️ Sélections tm_id : le run hebdomadaire a échoué\n<code>{exc}</code>",
            channel="incidents",
        )
        return

    logger.info(
        "Sélections tm_id : %d/%d sélections lues (%d illisibles), %d/%d joueurs reconnus ; non rapprochées : %s",
        report.nations_matched - report.nations_failed,
        report.nations_matched,
        report.nations_failed,
        report.players_matched,
        report.players_listed,
        report.unmatched_nations,
    )
    if report.nations_matched and report.nations_failed > report.nations_matched // 2:
        await send_alert(
            f"⚠️ Sélections tm_id : {report.nations_failed}/{report.nations_matched} listes illisibles "
            "(structure Transfermarkt changée ou blocage ?)",
            channel="incidents",
        )


def _resolve_clubs_blocking():
    """Resout les `transfermarkt_club_id` manquants, dans un thread dedie.

    Meme contrainte que `_run_sync_squads_blocking` (client HTTP synchrone,
    engine dedie NullPool) — voir sa docstring.

    Sans ce passage, un club entrant dans le referentiel (promu, bascule de
    saison) n'obtenait JAMAIS d'identifiant Transfermarkt : la resolution
    n'existait que dans le script manuel `run_squad_sync_once`, et le job
    quotidien ne selectionnait que les clubs deja resolus. Consequence
    observee le 05/09/2026 : 32 clubs des cinq grands championnats (Rayo
    Vallecano, Torino, Hamburger SV, Coventry City, ...) n'avaient aucun
    effectif synchronise depuis la bascule 2026-2027.
    """

    async def _run():
        client = TransfermarktClient()
        eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with sm() as session:
                return await resolve_and_store_club_ids(session, client=client)
        finally:
            client.close()
            await eng.dispose()

    return asyncio.run(_run())


async def job_sync_squads() -> None:
    """Daily at 04:30 UTC: reconcile Transfermarkt squads into `bzz_players`.

    Cadence decided by `should_run_today` (Tache 7): daily during the two
    mercato windows (summer/winter), weekly otherwise (see
    `app.ingestion.transfermarkt.schedule`). `None` means "nothing to do
    today" (already ran this week, off mercato) — a no-op, not an error.
    """
    logger.info("job_sync_squads: start")
    job_started_at = datetime.now(UTC)
    mode: str | None = None
    try:
        async with async_session() as session:
            last_weekly_result = await session.execute(
                select(func.max(SquadSyncRun.started_at)).where(
                    SquadSyncRun.mode == "weekly",
                    SquadSyncRun.status.in_(["ok", "partial"]),
                )
            )
            last_weekly_started_at = last_weekly_result.scalar_one_or_none()
            last_weekly = last_weekly_started_at.date() if last_weekly_started_at else None

            mode = should_run_today(date.today(), last_weekly)
            if mode is None:
                logger.info("job_sync_squads: no-op (hors fenêtre / hebdo déjà fait)")
                return

        # Ancrage AVANT selection : un club neuf au referentiel obtient son
        # identifiant Transfermarkt ici, donc son effectif est synchronise des
        # ce run et non jamais. Un echec de resolution ne doit pas empecher la
        # synchro des clubs deja ancres -> on log et on continue.
        try:
            rapport = await asyncio.to_thread(_resolve_clubs_blocking)
            logger.info(
                "job_sync_squads: resolution clubs -> %s resolus, %s clubs TM non "
                "apparies, %s canoniques sans id TM",
                rapport.resolved,
                len(rapport.unresolved_tm),
                len(rapport.unmatched_canonical),
            )
        except Exception as exc:
            logger.error(
                "job_sync_squads: resolution des clubs TM en echec (%s) — la synchro "
                "continue sur les clubs deja ancres.", exc, exc_info=True,
            )

        from app.ingestion.atlas_universe import PORTAL_LEAGUE_BASE

        async with async_session() as session:
            clubs_result = await session.execute(
                select(CanonicalTeam).where(
                    CanonicalTeam.transfermarkt_club_id.isnot(None),
                    CanonicalTeam.bzz_team_id.isnot(None),
                    # Équipes hors Bzzoiro et championnats hors registre : leurs
                    # effectifs viennent du portail CSV hebdomadaire (pas de
                    # scraping Transfermarkt quotidien en plus, risque de blocage).
                    CanonicalTeam.bzz_team_id > 0,
                    or_(
                        CanonicalTeam.league_api_id.is_(None),
                        CanonicalTeam.league_api_id < PORTAL_LEAGUE_BASE,
                    ),
                )
            )
            clubs = list(clubs_result.scalars().all())

        if not clubs:
            logger.warning(
                "job_sync_squads: aucun canonical_team avec transfermarkt_club_id + "
                "bzz_team_id renseignes, no-op (mode=%s)",
                mode,
            )
            return

        run, samples = await asyncio.to_thread(_run_sync_squads_blocking, clubs, mode)

        logger.info(
            "job_sync_squads: mode=%s status=%s clubs_ok=%s/%s players_updated=%s "
            "players_detached=%s",
            mode, run.status, run.clubs_ok, run.clubs_total,
            run.players_updated, run.players_detached,
        )

        if run.status in ("failed", "partial"):
            await surface_failure(run, samples, settings=settings)

    except Exception as exc:
        logger.error("job_sync_squads failed: %s", exc, exc_info=True)
        # `sync_squads` may never have run (or never reached the point where it
        # persists its own `SquadSyncRun` row) — without this, an exception here
        # would leave NEITHER a run row NOR the failure garde-fou triggered:
        # a silent death. Persist a minimal "failed" run on the MAIN loop's
        # shared `async_session` (safe here — unlike `_run_sync_squads_blocking`,
        # this coroutine runs on the worker's main event loop, the one that
        # owns `app.db.engine`) and surface it exactly like a normal failed run.
        # This block must never itself crash the scheduler: it is wrapped in
        # its own try/except, falling back to `logger.critical` as last resort.
        try:
            failed_run = SquadSyncRun(
                started_at=job_started_at,
                finished_at=datetime.now(UTC),
                mode=mode,
                status="failed",
                detail={"exception": repr(exc)},
            )
            async with async_session() as session:
                session.add(failed_run)
                await session.commit()
                await session.refresh(failed_run)
            await surface_failure(failed_run, {}, settings=settings)
            logger.critical(
                "job_sync_squads: run en exception, trace en run failed (id=%s) + garde-fou "
                "declenche.",
                failed_run.id,
            )
        except Exception:
            logger.critical(
                "job_sync_squads: echec du tracage du run failed / garde-fou suite a "
                "l'exception initiale (%s) — AUCUNE trace persistee pour cet echec.",
                exc,
                exc_info=True,
            )


async def job_deactivate_stale_wc_odds() -> None:
    """Hourly: deactivate WC outright odds not re-seen recently (dead markets)."""
    try:
        from app.ingestion.wc2026.sync_wc_outrights import deactivate_stale_outrights
        async with async_session() as session:
            count = await deactivate_stale_outrights(session)
        if count:
            logger.info("job_deactivate_stale_wc_odds: %d cotes désactivées", count)
    except Exception as exc:
        logger.exception("job_deactivate_stale_wc_odds failed: %s", exc)


async def job_capture_xg_opening() -> None:
    """Archive la premiere estimation xG publiee pour chaque match."""
    try:
        from app.services.xg_library import capture_opening

        async with async_session() as session:
            await capture_opening(session)
    except Exception as exc:
        logger.exception("job_capture_xg_opening failed: %s", exc)


async def job_capture_xg_closing() -> None:
    """Archive la derniere estimation xG avant le coup d'envoi."""
    try:
        from app.services.xg_library import capture_closing

        async with async_session() as session:
            await capture_closing(session)
    except Exception as exc:
        logger.exception("job_capture_xg_closing failed: %s", exc)


# ── PS3838 Anchor Resolution (Task 7) ────────────────────────────

# PS3838 ouvre ses lignes ~10 jours a l'avance : un match non ancre a moins de
# 7 jours est un bug, pas un cas limite. Un match non ancre est un match sans
# aucune recommandation (load_match_pricing renvoie None faute de xG).
_ANCHOR_ALERT_HORIZON = timedelta(days=7)
# Compétitions ajoutées le 24/11/2026 (tout l'Atlas) : PS3838 n'ouvre pas
# toujours leurs lignes une semaine à l'avance. On n'alerte qu'à l'approche
# du match, et seulement là où un book est lu (sans book, pas de reco à perdre).
_ANCHOR_ALERT_HORIZON_AUTRES = timedelta(hours=36)


def _anchor_alert_concerne(league: str | None, kickoff: datetime, now: datetime) -> bool:
    """Ce match sans xG mérite-t-il une alerte ?"""
    from app.ingestion.odds_scheduler import _league_key

    if league and not league.startswith("comp_"):
        return True  # championnats et sélections historiques : horizon complet
    if league in ("comp_8", "comp_83"):
        return True  # coupes d'Europe, déjà suivies à 7 jours
    return _league_key(league) is not None and kickoff - now <= _ANCHOR_ALERT_HORIZON_AUTRES


def _unanchored_alert_lines(rows, now: datetime) -> list[str]:
    """Libelles des matchs non ancres a moins de 7 jours. Vide = rien a signaler.

    Le libelle vient de noms d'equipe en base et part dans un message Telegram
    en HTML : un & (ou < / >) non echappe casse le parsing du message entier
    et l'alerte est perdue en silence (send_alert avale l'echec). On echappe
    donc la partie variable uniquement, jamais les balises <b> construites
    par l'appelant.
    """
    out = []
    for label, kickoff in rows:
        if kickoff is None:
            continue
        ko = kickoff if kickoff.tzinfo else kickoff.replace(tzinfo=UTC)
        delta = ko - now
        if timedelta(0) < delta < _ANCHOR_ALERT_HORIZON:
            safe_label = html.escape(label, quote=False)
            out.append(f"• {safe_label} ({ko:%d/%m %H:%M} UTC) — non ancré")
    return out


def _stale_odds_alert_lines(rows, now: datetime) -> list[str]:
    """Libelles des matchs ANCRES a moins de 7 jours mais sans cotes PS3838
    exploitables recentes (evenement disparu du flux, marche disparu, ou
    simplement jamais scrape). Vide = rien a signaler.

    La spec exige une alerte pour un match sans identifiant resolu OU sans
    cotes exploitables : cette fonction couvre la seconde cause, avec un
    libelle distinct de _unanchored_alert_lines pour que l'alerte Telegram
    ne melange pas les deux diagnostics. Meme echappement HTML, meme motif :
    voir la docstring de _unanchored_alert_lines.
    """
    out = []
    for label, kickoff in rows:
        if kickoff is None:
            continue
        ko = kickoff if kickoff.tzinfo else kickoff.replace(tzinfo=UTC)
        delta = ko - now
        if timedelta(0) < delta < _ANCHOR_ALERT_HORIZON:
            safe_label = html.escape(label, quote=False)
            out.append(f"• {safe_label} ({ko:%d/%m %H:%M} UTC) — ancré mais sans cotes")
    return out


async def job_resolve_ps3838_anchors() -> None:
    """Resout les ancrages PS3838 et signale les matchs proches restes orphelins."""
    try:
        from app.alerts import send_alert
        from app.ingestion.ps3838.anchor import resolve_anchors
        from app.ingestion.ps3838.client import fetch_events
        from app.models.fixtures import Fixture
        from app.models.match_odds import MatchOddsSnapshot
        from app.services.market_xg import MAX_SNAPSHOT_AGE, XG_BOOKMAKER

        events = await fetch_events()
        if not events:
            await send_alert(
                "🚨 <b>[Ev0] PS3838 injoignable</b>\n\n"
                "Aucun événement récupéré — le xG d'équipe ne sera plus calculé.",
                channel="incidents",
            )
            return

        async with async_session() as session:
            resolved, _ = await resolve_anchors(session, events)

            now = datetime.now(UTC)
            unanchored_rows = (await session.execute(
                select(
                    Fixture.home_team, Fixture.away_team, Fixture.kickoff_utc, Fixture.league
                ).where(
                    Fixture.ps3838_event_id.is_(None),
                    Fixture.kickoff_utc > now,
                    Fixture.kickoff_utc < now + _ANCHOR_ALERT_HORIZON,
                    Fixture.status.notin_(["finished", "cancelled", "postponed"]),
                ).order_by(Fixture.kickoff_utc)
            )).all()

            # Ancrees mais sans cotes PS3838 exploitables recemment : meme
            # horizon de proximite que ci-dessus, meme fenetre de fraicheur
            # que MarketXgService (MAX_SNAPSHOT_AGE) pour rester coherent
            # avec ce qui alimente reellement le pricing. Pas de colonne
            # dediee : on interroge simplement les snapshots existants.
            unanchored_rows = [
                (h, a, ko) for h, a, ko, lg in unanchored_rows
                if _anchor_alert_concerne(lg, ko, now)
            ]

            anchored_near = (await session.execute(
                select(
                    Fixture.id, Fixture.home_team, Fixture.away_team, Fixture.kickoff_utc,
                    Fixture.league,
                ).where(
                    Fixture.ps3838_event_id.isnot(None),
                    Fixture.kickoff_utc > now,
                    Fixture.kickoff_utc < now + _ANCHOR_ALERT_HORIZON,
                    Fixture.status.notin_(["finished", "cancelled", "postponed"]),
                ).order_by(Fixture.kickoff_utc)
            )).all()

            anchored_near = [
                (fid, h, a, ko) for fid, h, a, ko, lg in anchored_near
                if _anchor_alert_concerne(lg, ko, now)
            ]

            stale_rows: list[tuple[str, datetime]] = []
            if anchored_near:
                fresh_ids = set((await session.execute(
                    select(MatchOddsSnapshot.fixture_id).where(
                        MatchOddsSnapshot.fixture_id.in_([fid for fid, _, _, _ in anchored_near]),
                        MatchOddsSnapshot.bookmaker == XG_BOOKMAKER,
                        MatchOddsSnapshot.snapshot_utc >= now - MAX_SNAPSHOT_AGE,
                    ).distinct()
                )).scalars().all())
                stale_rows = [
                    (f"{h} - {a}", ko)
                    for fid, h, a, ko in anchored_near
                    if fid not in fresh_ids
                ]

        lines = _unanchored_alert_lines(
            [(f"{h} - {a}", ko) for h, a, ko in unanchored_rows], now
        ) + _stale_odds_alert_lines(stale_rows, now)
        logger.info(
            "PS3838 anchors: %d resolus, %d non ancres proches, %d ancres sans cotes proches",
            resolved, len(unanchored_rows), len(stale_rows),
        )

        if lines:
            await send_alert(
                f"🚨 <b>[Ev0] {len(lines)} match(s) sans ancrage ou sans cotes PS3838 à moins de 7j</b>\n\n"
                + "\n".join(lines[:10])
                + ("\n…" if len(lines) > 10 else "")
                + "\n\nCes matchs n'auront aucune recommandation.",
                channel="incidents",
            )
    except Exception as exc:
        logger.exception("job_resolve_ps3838_anchors failed: %s", exc)


SNAPSHOT_RETENTION_DAYS = 45
_PURGE_BATCH = 50_000

# Ce que la purge efface, et ce qu'elle garde pour toujours.
#
# player_odds_snapshots n'a JAMAIS contenu d'historique : sa contrainte
# d'unicite porte sur (fixture, bookmaker, marche, joueur) sans horodatage,
# donc chaque scrape ecrase le precedent. Une ligne = une selection = la
# derniere cote avant le coup d'envoi. La purger ne supprimait donc aucun
# doublon : elle supprimait les matchs passes, c'est-a-dire la seule matiere
# dont on dispose pour calibrer le pricing joueur. Elle en est retiree.
# Cout de la conservation : ~43 000 lignes par 45 jours, soit 115 Mo par an.
#
# match_odds_snapshots, lui, garde bien tout le mouvement de ligne : 107
# snapshots par selection en moyenne. On y efface les points intermediaires
# passe le delai, mais on conserve definitivement l'ouverture et la cloture —
# 1 % du volume, et c'est ce couple qui sert a mesurer le marche.
#
# Troisieme categorie protegee : les snapshots qu'une estimation de xG
# d'equipe designe nommement par input_snapshot_ids. Les effacer rendrait
# cette estimation non rejouable, ce que le modele team_xg cherche justement
# a eviter.
_PURGE_INTERMEDIAIRES = """
    WITH ancres AS (
        SELECT DISTINCT (e.value)::int AS id
        FROM team_xg_estimates t,
             LATERAL jsonb_array_elements_text(t.input_snapshot_ids) AS e(value)
        WHERE jsonb_typeof(t.input_snapshot_ids) = 'array'
    )
    DELETE FROM match_odds_snapshots WHERE id IN (
        SELECT t.id FROM (
            SELECT id,
                   row_number() OVER w AS rang_debut,
                   row_number() OVER (PARTITION BY fixture_id, bookmaker,
                                      market_type, outcome
                                      ORDER BY snapshot_utc DESC) AS rang_fin
            FROM match_odds_snapshots
            WHERE snapshot_utc < now() - make_interval(days => :d)
            WINDOW w AS (PARTITION BY fixture_id, bookmaker, market_type,
                         outcome ORDER BY snapshot_utc)
        ) t
        WHERE t.rang_debut > 1 AND t.rang_fin > 1
          AND NOT EXISTS (SELECT 1 FROM ancres a WHERE a.id = t.id)
        LIMIT :batch
    )
"""


async def job_purge_old_snapshots() -> None:
    """Daily 04:30 UTC: allege l'historique des cotes d'equipe.

    Ne touche plus aux cotes joueurs (voir le commentaire ci-dessus) et ne
    supprime que les points intermediaires du mouvement de ligne, en gardant
    l'ouverture et la cloture de chaque selection.

    Sans risque : les recos reglees portent leurs cotes en dur, le pricing et
    market_xg ne lisent que le dernier snapshot — qui est justement celui
    qu'on conserve. Suppression par lots pour eviter les locks longs.
    """
    try:
        deleted = 0
        while True:
            async with async_session() as session:
                res = await session.execute(
                    text(_PURGE_INTERMEDIAIRES),
                    {"d": SNAPSHOT_RETENTION_DAYS, "batch": _PURGE_BATCH},
                )
                await session.commit()
            n = res.rowcount or 0
            deleted += n
            if n < _PURGE_BATCH:
                break
        if deleted:
            logger.info(
                "job_purge_old_snapshots: %s points intermediaires supprimés "
                "(> %d jours) ; ouvertures, clôtures et cotes joueurs conservées",
                deleted, SNAPSHOT_RETENTION_DAYS,
            )
    except Exception as exc:
        logger.exception("job_purge_old_snapshots failed: %s", exc)


_HEALTH_STALE_H = 24
_HEALTH_BACKLOG_MAX = 20
# Part minimale des matchs Bzzoiro a 7 j qui doivent exister en fixtures
_HEALTH_CALENDRIER_RATIO_MIN = 0.8

# Traefik renouvelle a 30 jours de l'expiration. On alerte a 21 : si le
# renouvellement automatique echoue, il reste trois semaines pour reagir avant
# que le site ne devienne inaccessible (certificat invalide = telephones bloques).
_CERT_WARN_DAYS = 21


def _cert_expiry(host: str, timeout: float = 10.0) -> datetime | None:
    """Date d'expiration du certificat TLS servi par `host`. None si illisible."""
    import socket
    import ssl

    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                cert = ssock.getpeercert()
        return datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(tzinfo=UTC)
    except Exception as exc:
        logger.warning("Certificat de %s illisible: %s", host, exc)
        return None


def _cert_status(
    domains: list[str],
    now: datetime,
    fetch=_cert_expiry,
) -> list[tuple[str, int | None]]:
    """(hote, jours restants) pour chaque domaine. `None` = lecture impossible."""
    out: list[tuple[str, int | None]] = []
    for host in domains:
        expiry = fetch(host)
        out.append((host, None if expiry is None else (expiry - now).days))
    return out


def _cert_red_flags(statuses: list[tuple[str, int | None]]) -> list[str]:
    """Certificats trop proches de l'expiration.

    Un hote injoignable ne declenche rien : on verifie tous les jours et Traefik
    renouvelle bien avant le seuil, quelques echecs de lecture sont sans gravite.
    """
    return [
        f"certificat {host} expire dans {days}j"
        for host, days in statuses
        if days is not None and days < _CERT_WARN_DAYS
    ]


def _health_red_flags(row: dict, now: datetime) -> list[str]:
    """Indicateurs de santé au rouge. Liste vide = rien à signaler."""
    stale = timedelta(hours=_HEALTH_STALE_H)
    flags: list[str] = []

    for key, label in (
        ("last_player_odds", "cotes joueurs"),
        ("last_match_odds", "cotes matchs"),
    ):
        ts = row[key]
        if ts is None or (now - ts) > stale:
            flags.append(label)

    if row["backlog_settle"] > _HEALTH_BACKLOG_MAX:
        flags.append("backlog settlement")
    if row["recs_24h"] == 0:
        flags.append("aucune reco en 24h")

    # Calendrier : Bzzoiro connait les matchs a venir, mais encore faut-il
    # qu'ils deviennent des fixtures. Du 11/09 au 12/10/2026, plus aucune
    # n'a ete creee alors que bzz_events en comptait 260 : rien ne sonnait,
    # puisque le controle de coherence ne regarde que bzz_events.
    attendus = row.get("bzz_a_venir_7j") or 0
    presents = row.get("fixtures_a_venir_7j") or 0
    if attendus and presents < attendus * _HEALTH_CALENDRIER_RATIO_MIN:
        flags.append(f"calendrier incomplet ({presents}/{attendus} matchs à 7 j)")

    return flags


async def job_daily_health_report() -> None:
    """Daily 08:00 UTC : détecte les morts silencieuses qui ne lèvent aucune
    exception (scraper arrêté, données figées).

    Ne sonne (`incidents`) que si un indicateur est au rouge ; sinon le rapport
    tombe sur `autopilot`, consultable. Un rapport quotidien identique qu'il
    aille bien ou mal finit par ne plus être lu — donc à ne plus alerter."""
    try:
        from app.alerts import send_alert
        from app.services.competitions import SYNCED_COMPETITION_IDS

        ligues_calendrier = sorted(SYNCED_COMPETITION_IDS)
        async with async_session() as session:
            row = (await session.execute(text("""
                SELECT
                  (SELECT max(scraped_at) FROM player_odds_snapshots)          AS last_player_odds,
                  (SELECT max(created_at) FROM match_odds_snapshots)           AS last_match_odds,
                  (SELECT count(*) FROM wc2026_outright_odds WHERE is_active)  AS wc_odds_actives,
                  (SELECT max(computed_at) FROM wc2026_player_pricing)         AS wc_pricing_at,
                  (SELECT count(*) FROM recommendations
                    WHERE created_at > now() - interval '24 hours')            AS recs_24h,
                  (SELECT count(*) FROM recommendations
                    WHERE status = 'pending')                                  AS recs_pending,
                  (SELECT count(*) FROM bzz_events
                    WHERE event_date BETWEEN now() AND now() + interval '7 days'
                      AND league_api_id = ANY(:ligues))                        AS bzz_a_venir_7j,
                  (SELECT count(*) FROM fixtures
                    WHERE kickoff_utc BETWEEN now() AND now() + interval '7 days') AS fixtures_a_venir_7j,
                  (SELECT count(*) FROM autopilot_decisions d
                    JOIN recommendations r ON r.id = d.recommendation_id
                    JOIN fixtures f ON f.id = r.fixture_id
                    WHERE d.result IS NULL AND f.status = 'finished')          AS backlog_settle
            """), {"ligues": ligues_calendrier})).mappings().one()

        now = datetime.now(UTC)

        def age(ts) -> str:
            if ts is None:
                return "jamais"
            mins = int((now - ts).total_seconds() // 60)
            if mins < 60:
                return f"il y a {mins} min"
            if mins < 48 * 60:
                return f"il y a {mins // 60}h{mins % 60:02d}"
            return f"il y a {mins // 1440}j ⚠️"

        # Lecture TLS bloquante -> thread, pour ne pas figer la boucle du scheduler
        domains = [d.strip() for d in settings.cert_check_domains.split(",") if d.strip()]
        certs = await asyncio.to_thread(_cert_status, domains, now) if domains else []

        red = _health_red_flags(row, now) + _cert_red_flags(certs)
        title = (
            f"🚨 <b>[Ev0] Santé — {', '.join(red)}</b>"
            if red
            else "🩺 <b>[Ev0] Santé quotidienne</b>"
        )
        cert_lines = "".join(
            f"\nCertificat {host} : " + ("illisible ⚠️" if days is None else f"{days} j")
            for host, days in certs
        )
        msg = (
            f"{title}\n\n"
            f"Cotes joueurs : {age(row['last_player_odds'])}\n"
            f"Cotes matchs : {age(row['last_match_odds'])}\n"
            f"Outrights WC actifs : {row['wc_odds_actives']}\n"
            f"Pricing WC : {age(row['wc_pricing_at'])}\n"
            f"Recos 24h : {row['recs_24h']} (pending: {row['recs_pending']})\n"
            f"Backlog settle : {row['backlog_settle']} décision(s)\n"
            f"Calendrier 7 j : {row['fixtures_a_venir_7j']} fixtures / "
            f"{row['bzz_a_venir_7j']} matchs Bzzoiro"
            f"{cert_lines}"
        )
        await send_alert(msg, channel="incidents" if red else "autopilot")
    except Exception as exc:
        logger.exception("job_daily_health_report failed: %s", exc)


# ── Scheduler Setup ───────────────────────────────────────────────


def create_scheduler() -> AsyncIOScheduler:
    """Create and configure the scheduler."""
    # misfire_grace_time : par défaut APScheduler SAUTE un job lancé avec plus
    # d'une seconde de retard. Un job long qui occupe la boucle (import
    # carrières de 05:00) faisait ainsi sauter le référentiel d'expansion de
    # 05:15 (constaté le 18/11 : « missed by 0:00:09 ») — clubs des nouveaux
    # championnats jamais rattachés. Une heure de tolérance ; `coalesce`
    # évite de rejouer plusieurs fois un job en retard.
    scheduler = AsyncIOScheduler(job_defaults={"misfire_grace_time": 3600, "coalesce": True})

    # Fixtures: Every 30 min (Bzzoiro — create missing + fix placeholders).
    # Frequent interval needed during knockout stages so team names are resolved
    # shortly after each match result is known in Bzzoiro.
    scheduler.add_job(
        job_sync_fixtures,
        IntervalTrigger(minutes=30),
        id="sync_fixtures",
        name="Sync fixtures from Bzzoiro (create + placeholder resolution)",
        replace_existing=True,
    )

    # Match events: handled by settle_pipeline (every 30 min)

    # Autopilot run: Every 2 hours (after recommendations)
    scheduler.add_job(
        job_autopilot_run,
        IntervalTrigger(hours=2),
        id="autopilot_run",
        name="Autopilot: evaluate today's VALUE recs",
        replace_existing=True,
    )

    # Autopilot settle: Daily at 09:00 UTC
    scheduler.add_job(
        job_autopilot_settle,
        CronTrigger(hour=9, minute=0),
        id="autopilot_settle",
        name="Autopilot: settle paper trades from match events",
        replace_existing=True,
    )

    # Expire recommendations: Every 5 minutes
    scheduler.add_job(
        job_expire_recommendations,
        IntervalTrigger(minutes=5),
        id="expire_recommendations",
        name="Expire pending recommendations past kickoff",
        replace_existing=True,
    )

    # Settlement pipeline: every 30 min (auto-finish → Bzzoiro incidents → settle)
    scheduler.add_job(
        job_settle_pipeline,
        IntervalTrigger(minutes=30),
        id="settle_pipeline",
        name="Settlement pipeline: auto-finish + match events + settle",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Autopilot re-optimize: Weekly Sunday at 03:00 UTC
    scheduler.add_job(
        job_autopilot_reoptimize,
        CronTrigger(day_of_week="sun", hour=3, minute=0),
        id="autopilot_reoptimize",
        name="Autopilot: Optuna hyperparameter re-optimization",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Odds scheduler tick: every 60 seconds
    scheduler.add_job(
        job_odds_scheduler_tick,
        IntervalTrigger(seconds=60),
        id="job_odds_scheduler_tick",
        name="Odds scheduler: adaptive Betclic+Unibet scraping based on KO distance",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # ── Bzzoiro jobs ───────────────────────────────────────────────

    # Bzzoiro reference (leagues + teams): daily at 02:00 UTC
    scheduler.add_job(
        job_sync_bzzoiro_reference,
        CronTrigger(hour=2, minute=0),
        id="sync_bzzoiro_reference",
        name="Sync Bzzoiro leagues and teams reference data",
        replace_existing=True,
    )

    # Bzzoiro players: daily at 03:00 UTC
    scheduler.add_job(
        job_sync_bzzoiro_players,
        CronTrigger(hour=3, minute=0),
        id="sync_bzzoiro_players",
        name="Sync Bzzoiro player roster data",
        replace_existing=True,
    )

    # Bzzoiro season stats aggregation: daily at 04:00 UTC
    scheduler.add_job(
        job_aggregate_season_stats,
        CronTrigger(hour=4, minute=0),
        id="aggregate_season_stats",
        name="Aggregate Bzzoiro per-match stats into season totals",
        replace_existing=True,
    )

    # Transfermarkt squad sync: daily at 04:30 UTC (mercato: daily, season: weekly —
    # cadence itself decided at runtime by should_run_today, see job docstring)
    scheduler.add_job(
        job_sync_squads,
        CronTrigger(hour=4, minute=30),
        id="sync_squads",
        name="Sync effectifs Transfermarkt (mercato: quotidien, saison: hebdo)",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Import carriere Transfermarkt : 05:00 UTC, apres la synchro des effectifs
    # (04:30) pour que les joueurs arrives la veille soient deja dans
    # bzz_players quand la file d'attente est construite.
    # max_instances=1 + coalesce : un lot peut durer une vingtaine de minutes,
    # deux lots concurrents doubleraient la cadence de requetes vers
    # Transfermarkt et se disputeraient les memes joueurs.
    scheduler.add_job(
        job_import_careers,
        CronTrigger(hour=5, minute=0),
        id="import_careers",
        name="Import carrieres Transfermarkt (lot nocturne)",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Seed Wikidata tm_id (jalon 3/5 contournement rate-limit TM) : hebdo,
    # lundi 03:00 UTC. Alimente player_tm_ids en amont du lot carriere
    # nocturne (05:00) — jamais Transfermarkt, requete SPARQL seulement.
    # max_instances=1 + coalesce : un run pagine ~221k lignes (plusieurs
    # minutes), deux runs concurrents n'apportent rien et doublent la charge
    # reseau pour rien.
    scheduler.add_job(
        job_seed_tm_ids_wikidata,
        CronTrigger(day_of_week="mon", hour=3, minute=0),
        id="seed_tm_ids_wikidata",
        name="Seed Wikidata tm_id (contournement rate-limit Transfermarkt)",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Sélections nationales -> tm_id joueurs : hebdo, mardi 03:30 UTC (hors
    # créneau Wikidata du lundi et avant le lot carrière de 05:00). ~120
    # pages TM à 2 s = ~5 min.
    scheduler.add_job(
        job_national_tm_ids,
        CronTrigger(day_of_week="tue", hour=3, minute=30),
        id="national_tm_ids",
        name="Sélections nationales -> tm_id joueurs (Transfermarkt)",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Univers Atlas : lundi 22:00 UTC (après la synchro quotidienne, avant
    # les carrières du portail du mardi qui servent les joueurs nouvellement
    # rattachés). ~2 300 pages Bzzoiro (forfait illimité) + 78 CSV GitHub.
    scheduler.add_job(
        job_atlas_universe,
        CronTrigger(day_of_week="mon", hour=22, minute=0),
        id="atlas_universe",
        name="Univers Atlas <- Bzzoiro complet + portail CSV",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Carrières depuis le portail CSV public : mardi et vendredi 04:15 UTC
    # (après les tm_id des sélections, la campagne du portail démarre le lundi
    # et s'étale). Fichiers GitHub, pas Transfermarkt : aucun risque de blocage.
    scheduler.add_job(
        job_portal_careers,
        CronTrigger(day_of_week="tue,fri", hour=4, minute=15),
        id="portal_careers",
        name="Carrières joueurs <- portail CSV (78 championnats)",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Bzzoiro events: every 6 hours
    scheduler.add_job(
        job_sync_bzzoiro_events,
        IntervalTrigger(hours=6),
        id="sync_bzzoiro_events",
        name="Sync Bzzoiro match events (goals, assists)",
        replace_existing=True,
    )

    # Bzzoiro player stats: every 6 hours, offset 1h from events
    scheduler.add_job(
        job_sync_bzzoiro_player_stats,
        IntervalTrigger(hours=6, start_date="2000-01-01T01:00:00"),
        id="sync_bzzoiro_player_stats",
        name="Sync Bzzoiro per-match player stats (14 days back)",
        replace_existing=True,
    )

    # Régime d'approche : toutes les 10 min, mais ne déclenche un sync que si
    # un coup d'envoi est dans les 3 heures. C'est ce qui fait arriver les
    # compos avant le match — le job à 6 h les captait souvent après.
    scheduler.add_job(
        job_sync_bzzoiro_events_approche,
        IntervalTrigger(minutes=10),
        id="sync_bzzoiro_events_approche",
        name="Sync Bzzoiro events — régime d'approche",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Bzzoiro full-season events refresh: weekly Monday 01:00 UTC
    scheduler.add_job(
        job_sync_bzzoiro_events_full_season,
        CronTrigger(day_of_week="mon", hour=1, minute=0),
        id="sync_bzzoiro_events_full_season",
        name="Sync Bzzoiro events — full season refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Bzzoiro full-season player stats refresh: weekly Monday 02:30 UTC (after full events)
    scheduler.add_job(
        job_sync_bzzoiro_player_stats_full_season,
        CronTrigger(day_of_week="mon", hour=2, minute=30),
        id="sync_bzzoiro_player_stats_full_season",
        name="Sync Bzzoiro player stats — full season refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Referentiel d'expansion (45 ligues hors big-5/C1/international) :
    # quotidien, 05:15 UTC — apres players (03:00), aggregate (04:00), squads
    # (04:30) et l'import carriere (05:00). N'appelle jamais le controle de
    # coherence du calendrier paris (voir docstring du job) : volontairement
    # un job distinct de sync_bzzoiro_events.
    scheduler.add_job(
        job_sync_referentiel_expansion,
        CronTrigger(hour=5, minute=15),
        id="sync_referentiel_expansion",
        name="Sync referentiel Joueurs — ligues d'expansion (hors pipeline paris)",
        replace_existing=True,
    )

    # Bzzoiro predictions: daily at 07:45 UTC
    scheduler.add_job(
        job_sync_bzzoiro_predictions,
        CronTrigger(hour=7, minute=45),
        id="sync_bzzoiro_predictions",
        name="Sync Bzzoiro match predictions",
        replace_existing=True,
    )

    # Bzzoiro odds sync — toutes les heures
    scheduler.add_job(
        job_sync_bzzoiro_odds,
        trigger=IntervalTrigger(hours=1),
        id="sync_bzzoiro_odds",
        replace_existing=True,
        max_instances=1,
    )

    # Compos des matchs a venir. 5 minutes : c'est le delai maximal entre la
    # publication de la compo officielle par Bzzoiro et sa disponibilite chez
    # nous. La regle d'interrogation evite la veille inutile entre-temps.
    scheduler.add_job(
        job_sync_compos_avant_match,
        IntervalTrigger(minutes=5),
        id="sync_compos_avant_match",
        name="Compos Bzzoiro — matchs a venir",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Donnees d'apres match — definitives, une passe horaire suffit.
    scheduler.add_job(
        job_sync_donnees_apres_match,
        IntervalTrigger(hours=1),
        id="sync_donnees_apres_match",
        name="Tirs, stats et compos Bzzoiro — matchs termines",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Bzzoiro lineups sync — toutes les 30 min
    scheduler.add_job(
        job_sync_bzzoiro_lineups,
        trigger=IntervalTrigger(minutes=30),
        id="sync_bzzoiro_lineups",
        replace_existing=True,
        max_instances=1,
    )

    # Fixture status + scores: every hour — marks finished + populates home/away scores
    scheduler.add_job(
        job_sync_fixture_status,
        IntervalTrigger(hours=1),
        id="sync_fixture_status",
        name="Sync fixture status and scores from BzzEvent",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # WC2026 squads: daily at 05:00 UTC (squads rarely change; covers late call-ups)
    scheduler.add_job(
        job_sync_wc_squads,
        CronTrigger(hour=5, minute=0),
        id="sync_wc_squads",
        name="Sync WC2026 official squads from Bzzoiro",
        replace_existing=True,
    )

    # Rétention snapshots de cotes (04:30 UTC)
    scheduler.add_job(
        job_purge_old_snapshots,
        CronTrigger(hour=4, minute=30),
        id="purge_old_snapshots",
        name="Allègement du mouvement de ligne > 45 jours "
             "(ouvertures, clôtures et cotes joueurs conservées)",
        replace_existing=True,
    )

    # Santé quotidienne (08:00 UTC) — canal selon l'état des indicateurs
    scheduler.add_job(
        job_daily_health_report,
        CronTrigger(hour=8, minute=0),
        id="daily_health_report",
        name="Résumé santé quotidien (fraîcheur données, backlog) → alerte ops",
        replace_existing=True,
    )

    # WC2026 stale outright odds: hourly safety net — a dead odds line shown
    # as active fabricates false edges on the pricing page.
    scheduler.add_job(
        job_deactivate_stale_wc_odds,
        IntervalTrigger(hours=1),
        id="deactivate_stale_wc_odds",
        name="Deactivate WC2026 outright odds not seen for 3+ days",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # WC2026 match stats: every 5 min — picks up newly finished matches
    # automatically. Idle runs cost one DB query (early return when no new
    # finished match lacks stats); when a match finishes, stats sync then
    # advancement + player pricing recompute (classement + cotes à jour).
    scheduler.add_job(
        job_sync_wc_match_stats,
        IntervalTrigger(minutes=5),
        id="sync_wc_match_stats",
        name="Sync WC2026 player stats for finished matches",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # WC2026 bracket simulation: every hour — recomputes ELO + advancement probs
    scheduler.add_job(
        job_sync_wc_bracket,
        IntervalTrigger(hours=1),
        id="sync_wc_bracket",
        name="Recompute WC2026 bracket advancement probabilities (ELO + Monte Carlo)",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Bibliotheque xG (Task 6) : archivage definitif ouverture + closing
    scheduler.add_job(
        job_capture_xg_opening,
        IntervalTrigger(hours=1),
        id="capture_xg_opening",
        name="Archive l'ouverture xG des matchs nouvellement cotes",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    scheduler.add_job(
        job_capture_xg_closing,
        IntervalTrigger(minutes=30),
        id="capture_xg_closing",
        name="Archive le closing xG des matchs commences",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    scheduler.add_job(
        job_resolve_ps3838_anchors,
        IntervalTrigger(hours=1),
        id="resolve_ps3838_anchors",
        name="Résout les ancrages PS3838 et signale les matchs orphelins",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    return scheduler


# ── Main Entry Point ──────────────────────────────────────────────


async def main():
    """Main worker entry point."""
    logger.info("Starting Ev0 worker...")

    # Alerte ops sur toute erreur loggée (les jobs attrapent leurs exceptions,
    # donc un listener APScheduler seul ne suffit pas). Dédup 15 min intégrée.
    from apscheduler.events import EVENT_JOB_ERROR

    from app.alerts import ErrorAlertHandler, alert_bg

    _error_handler = ErrorAlertHandler(level=logging.ERROR)
    logging.getLogger("app").addHandler(_error_handler)
    logging.getLogger("__main__").addHandler(_error_handler)

    scheduler = create_scheduler()

    def _on_job_error(event) -> None:
        alert_bg(
            f"🔴 [Ev0 worker] Job '{event.job_id}' a levé une exception:\n"
            f"{event.exception}",
            channel="incidents",
        )

    scheduler.add_listener(_on_job_error, EVENT_JOB_ERROR)
    scheduler.start()

    logger.info("Scheduler started. Jobs:")
    for job in scheduler.get_jobs():
        logger.info("  - %s: %s", job.name, job.trigger)

    # Run initial sync on startup — events FIRST so fixture sync finds fresh BzzEvent rows
    logger.info("Running initial sync...")
    if settings.bzzoiro_api_key:
        await job_sync_bzzoiro_events()
    await job_sync_fixtures()
    from app.ingestion.bzzoiro.sync_fixture_status import sync_fixture_status_from_bzz
    async with async_session() as session:
        await sync_fixture_status_from_bzz(session)
    await job_sync_match_events()
    await job_sync_wc_bracket()
    await job_sync_wc_match_stats()
    # Ancrage PS3838 juste apres la sync des fixtures : sans ca, un demarrage
    # laisse ps3838_event_id a NULL partout jusqu'au prochain passage du job
    # planifie, donc aucune recommandation sur tout le site pendant des heures.
    await job_resolve_ps3838_anchors()

    # Keep running
    try:
        while True:
            await asyncio.sleep(60)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down worker...")
        scheduler.shutdown()
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
