"""Recommendations API endpoints."""

import logging
from datetime import UTC, date, datetime
from enum import StrEnum
from math import ceil
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._badges import MatchBadges, badge_fields_for_fixtures
from app.db import get_db
from app.ingestion.odds import normalize_selection_name
from app.models.bankroll import BankrollEntry
from app.models.bzzoiro import BzzPlayer
from app.models.fixtures import Fixture as FixtureModel
from app.models.recommendations import Recommendation as RecommendationModel
from app.rate_limit import limiter
from app.services.competitions import competition_clause, league_key_for
from app.services.recommendation_service import get_recommendations_for_date
from app.strategy.selector import RecommendationFilter

logger = logging.getLogger(__name__)

router = APIRouter()


import unicodedata


def _norm_name(name: str) -> str:
    """Lowercase + strip diacritics + normalize hyphens/spaces for fuzzy matching."""
    nfkd = unicodedata.normalize("NFKD", name)
    ascii_name = "".join(c for c in nfkd if not unicodedata.combining(c))
    return ascii_name.strip().lower().replace("-", " ")


def _resolve_team(
    player_name: str,
    home_team: str,
    away_team: str,
    bzz_teams: dict[str, list[str]],
    explanation: dict,
) -> str:
    """Return the team name for a player in a given fixture.

    Priority: explanation.team → bzz_players lookup → empty string.
    bzz_teams maps normalised player name → list of team names from bzz_players.
    """
    team = (explanation or {}).get("team", "")
    if team:
        return team

    norm = _norm_name(player_name)
    candidates = bzz_teams.get(norm, [])
    for candidate in candidates:
        if candidate.lower() == home_team.lower():
            return home_team
        if candidate.lower() == away_team.lower():
            return away_team
    return ""


async def _batch_player_teams(
    db: AsyncSession,
    player_names: list[str],
) -> dict[str, list[str]]:
    """Return {normalised_name: [team_name, ...]} from bzz_players."""
    if not player_names:
        return {}
    from sqlalchemy import func as sql_func
    result = await db.execute(
        select(
            BzzPlayer.name,
            sql_func.coalesce(BzzPlayer.loan_team_name, BzzPlayer.current_team_name).label("team"),
        ).where(BzzPlayer.name.isnot(None))
    )
    norm_names = {_norm_name(n) for n in player_names}
    out: dict[str, list[str]] = {}
    for row in result:
        if row.team is None:
            continue
        norm = _norm_name(row.name)
        if norm in norm_names:
            out.setdefault(norm, []).append(row.team)
    return out


class MarketType(StrEnum):
    """Market type enum."""

    GOALSCORER = "goalscorer"
    ASSIST = "assist"
    H2H = "h2h"
    STANDARD = "standard"
    SUPERSUB = "supersub"


def _filtre_marche(market_type: MarketType):
    """Buteur / Passeur : les recos joueurs sont stockees en market_type
    standard / supersub (avec ou sans remplacant), le pari lui-meme est dans
    bet_type. Filtrer sur market_type seul ne trouvait plus aucun buteur."""
    if market_type in (MarketType.GOALSCORER, MarketType.ASSIST):
        return or_(
            RecommendationModel.market_type == market_type.value,
            RecommendationModel.bet_type == market_type.value,
        )
    return RecommendationModel.market_type == market_type.value


class Classification(StrEnum):
    """Recommendation classification."""

    VALUE = "VALUE"
    NO_VALUE = "NO_VALUE"
    AVOID = "AVOID"


class RecommendationStatus(StrEnum):
    """Recommendation status enum."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"
    EXPIRED = "expired"


class Recommendation(MatchBadges):
    """A betting recommendation."""

    id: int
    fixture_id: str
    fixture_name: str
    kickoff_utc: str
    player_name: str
    # Identifiant Atlas (bzz_players.api_id), None si non relie : pas de lien fiche.
    player_id: int | None = None
    team: str
    market_type: MarketType
    fair_odds: float
    best_bookmaker: str
    best_odds: float
    edge: float
    classification: Classification
    confidence: float
    explanation: dict
    status: RecommendationStatus = RecommendationStatus.PENDING
    decided_utc: str | None = None
    xg_source: str | None = None
    is_pen_taker: bool = False
    supersub_market_type: str | None = None  # "standard" ou "supersub"
    bet_type: str | None = None              # "goal" ou "assist"


class RecommendationsResponse(BaseModel):
    """Response with list of recommendations."""

    date: str | None = None
    count: int = 0
    recommendations: list[Recommendation]
    error: str | None = None
    # Pagination
    total: int = 0
    page: int = 1
    page_size: int = 50
    pages: int = 1


@router.get("/recommendations", response_model=RecommendationsResponse)
async def get_recommendations(
    db: Annotated[AsyncSession, Depends(get_db)],
    target_date: Annotated[date | None, Query(description="Date for recommendations (default: today)")] = None,
    market_type: Annotated[MarketType | None, Query(description="Filter by market type")] = None,
    league: Annotated[str | None, Query(description="Etiquette historique de competition (ancien filtre)")] = None,
    competition_api_id: Annotated[int | None, Query(description="Identifiant de competition Atlas (prime sur league)")] = None,
    min_edge: Annotated[float, Query(description="Minimum edge threshold")] = 0.05,
    status_filter: Annotated[str | None, Query(description="Filter by status: pending, approved, rejected, all")] = None,
    page: Annotated[int, Query(ge=1, description="Page number (view-all only)")] = 1,
    page_size: Annotated[int, Query(ge=1, le=200, description="Items per page (view-all only)")] = 50,
) -> RecommendationsResponse:
    """Get betting recommendations for a given date."""
    # ── View All mode (no target_date) ─────────────────────────────────
    if target_date is None:
        effective_status = status_filter or "pending"
        if effective_status == "all":
            status_clause = RecommendationModel.status.in_(["pending", "approved", "rejected"])
            kickoff_clause = None
        elif effective_status in ("approved", "rejected"):
            status_clause = RecommendationModel.status == effective_status
            kickoff_clause = None
        else:
            status_clause = RecommendationModel.status == "pending"
            kickoff_clause = FixtureModel.kickoff_utc >= datetime.now(UTC)

        filters = [status_clause]
        if kickoff_clause is not None:
            filters.append(kickoff_clause)
        if market_type:
            filters.append(_filtre_marche(market_type))
        clause = competition_clause(
            FixtureModel.league, FixtureModel.competition_api_id, league, competition_api_id
        )
        if clause is not None:
            filters.append(clause)
        if min_edge > 0:
            filters.append(RecommendationModel.edge >= min_edge)

        base_query = (
            select(RecommendationModel, FixtureModel)
            .join(FixtureModel, RecommendationModel.fixture_id == FixtureModel.id)
            .where(*filters)
        )

        count_result = await db.execute(
            select(func.count()).select_from(base_query.subquery())
        )
        total = count_result.scalar() or 0

        if effective_status == "pending":
            order_clause = FixtureModel.kickoff_utc.asc()
        elif effective_status in ("approved", "rejected"):
            order_clause = RecommendationModel.decided_utc.desc()
        else:  # "all"
            order_clause = FixtureModel.kickoff_utc.desc()

        result = await db.execute(
            base_query
            .order_by(order_clause)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = result.all()

        bzz_teams = await _batch_player_teams(db, [rec.player_name for rec, _ in rows])
        badge_map = await badge_fields_for_fixtures(db, [fix for _, fix in rows])

        recommendations = [
            Recommendation(
                id=rec.id,
                fixture_id=fix.external_id,
                fixture_name=f"{fix.home_team} vs {fix.away_team}",
                kickoff_utc=fix.kickoff_utc.isoformat(),
                player_name=rec.player_name,
                player_id=rec.player_id,
                team=_resolve_team(rec.player_name, fix.home_team, fix.away_team, bzz_teams, rec.explanation or {}),
                market_type=rec.market_type,
                fair_odds=rec.fair_odds,
                best_bookmaker=rec.best_bookmaker,
                best_odds=rec.best_odds,
                edge=rec.edge,
                classification=rec.classification,
                confidence=rec.confidence,
                explanation=rec.explanation or {},
                status=rec.status,
                decided_utc=rec.decided_utc.isoformat() if rec.decided_utc else None,
                xg_source=rec.xg_source,
                is_pen_taker=getattr(rec, "is_pen_taker", False) or False,
                supersub_market_type=rec.market_type.value if rec.market_type else None,
                bet_type=getattr(rec, "bet_type", None),
                **badge_map[fix.id],
            )
            for rec, fix in rows
        ]
        pages_count = max(1, ceil(total / page_size))
        return RecommendationsResponse(
            recommendations=recommendations,
            total=total,
            page=page,
            page_size=page_size,
            pages=pages_count,
        )
    # ── Date mode (existing behaviour) ─────────────────────────────────
    effective_date = target_date
    dt = datetime.combine(effective_date, datetime.min.time(), tzinfo=UTC)

    error_msg = None
    try:
        filter_config = RecommendationFilter(min_edge=min_edge)
        if market_type:
            filter_config.markets = [market_type.value]
        effective_league = (
            league_key_for(competition_api_id) if competition_api_id is not None else league
        )
        if effective_league:
            filter_config.leagues = [effective_league]
        raw_recs, _ = await get_recommendations_for_date(dt, db, filter_config)
    except Exception as exc:
        logger.error("Failed to generate recommendations: %s", exc, exc_info=True)
        error_msg = "Failed to generate recommendations. Please try again later."
        raw_recs = []

    # Persist recs to DB so PATCH can look up by integer id
    if raw_recs:
        try:
            # Build fixture external_id → DB integer id map
            ext_ids = {r.get("fixture_id", "") for r in raw_recs if r.get("fixture_id")}
            fix_result = await db.execute(
                select(FixtureModel.external_id, FixtureModel.id).where(
                    FixtureModel.external_id.in_(ext_ids)
                )
            )
            fixture_map: dict[str, int] = {row.external_id: row.id for row in fix_result}

            # Load all existing recs for these fixtures (any date) —
            # the UniqueConstraint is on (fixture_id, player_name, market_type),
            # not scoped to a date, so we must look across all dates.
            fixture_db_ids = list(fixture_map.values())
            existing_result = await db.execute(
                select(RecommendationModel).where(
                    RecommendationModel.fixture_id.in_(fixture_db_ids)
                )
            )
            # Nom normalisé : les recos d'avant la tâche 8 portent la graphie
            # bookmaker, les nouvelles le nom Atlas — même joueur, même clé.
            # Par identifiant joueur d'abord (graphies différentes du même
            # joueur), le nom normalisé restant pour les recos sans identifiant.
            existing_by_key: dict[tuple, int] = {}
            existing_by_pid: dict[tuple, int] = {}
            for r in existing_result.scalars():
                existing_by_key[(r.fixture_id, normalize_selection_name(r.player_name), r.market_type)] = r.id
                if r.player_id is not None:
                    existing_by_pid[(r.fixture_id, r.player_id, r.market_type)] = r.id

            now = datetime.now(UTC)
            new_db_recs: list[tuple[dict, RecommendationModel]] = []
            for rec in raw_recs:
                fix_db_id = fixture_map.get(rec.get("fixture_id", ""))
                if fix_db_id is None:
                    continue
                key = (fix_db_id, normalize_selection_name(rec["player_name"]), rec["market_type"])
                pid_key = (fix_db_id, rec.get("player_id"), rec["market_type"])
                if rec.get("player_id") is not None and pid_key in existing_by_pid:
                    rec["_db_id"] = existing_by_pid[pid_key]
                elif key in existing_by_key:
                    rec["_db_id"] = existing_by_key[key]
                else:
                    expl = rec.get("explanation") or {}
                    db_rec = RecommendationModel(
                        fixture_id=fix_db_id,
                        player_id=rec.get("player_id"),
                        player_name=rec["player_name"],
                        market_type=rec["market_type"],
                        lambda_intensity=float(expl.get("lambda", 0) or 0),
                        fair_probability=round(1.0 / rec["fair_odds"], 6) if rec.get("fair_odds", 0) > 0 else 0.0,
                        fair_odds=rec.get("fair_odds", 0.0),
                        best_bookmaker=rec.get("best_bookmaker", ""),
                        best_odds=rec.get("market_odds", 0.0),
                        edge=rec.get("edge", 0.0),
                        classification=rec.get("classification", "NO_VALUE"),
                        confidence=rec.get("confidence", 0.5),
                        explanation=expl,
                        generated_utc=now,
                        xg_source=rec.get("xg_source"),
                        is_pen_taker=rec.get("is_pen_taker", False) or False,
                    )
                    new_db_recs.append((rec, db_rec))

            if new_db_recs:
                db.add_all([r for _, r in new_db_recs])
                try:
                    await db.flush()
                    for rec, db_rec in new_db_recs:
                        rec["_db_id"] = db_rec.id
                    await db.commit()
                except Exception:
                    # Unique constraint violation from concurrent request — roll back
                    # and re-fetch the rows that the other request already inserted.
                    await db.rollback()
                    refetch_result = await db.execute(
                        select(RecommendationModel).where(
                            RecommendationModel.fixture_id.in_(fixture_db_ids)
                        )
                    )
                    refetched: dict[tuple, int] = {
                        (r.fixture_id, normalize_selection_name(r.player_name), r.market_type): r.id
                        for r in refetch_result.scalars()
                    }
                    for rec, _ in new_db_recs:
                        fix_db_id = fixture_map.get(rec.get("fixture_id", ""))
                        key = (fix_db_id, normalize_selection_name(rec["player_name"]), rec["market_type"])
                        if key in refetched:
                            rec["_db_id"] = refetched[key]
        except Exception as exc:
            logger.warning("Could not persist recommendations to DB: %s", exc)

    # Load current statuses from DB for all rec ids
    db_ids = [rec["_db_id"] for rec in raw_recs if rec.get("_db_id")]
    status_map: dict[int, str] = {}
    if db_ids:
        status_rows = await db.execute(
            select(RecommendationModel.id, RecommendationModel.status).where(
                RecommendationModel.id.in_(db_ids)
            )
        )
        status_map = {row.id: row.status for row in status_rows}

    # Ecussons/competition : une requete pour tout le lot (fixtures par external_id)
    badge_by_ext: dict[str, dict] = {}
    ext_for_badges = {r.get("fixture_id", "") for r in raw_recs if r.get("fixture_id")}
    if ext_for_badges:
        fx_rows = (await db.execute(
            select(FixtureModel).where(FixtureModel.external_id.in_(ext_for_badges))
        )).scalars().all()
        by_id = await badge_fields_for_fixtures(db, fx_rows)
        badge_by_ext = {fx.external_id: by_id[fx.id] for fx in fx_rows}

    # Transform to response models
    recommendations = []
    for rec in raw_recs:
        db_id = rec.get("_db_id")
        if db_id is None:
            continue  # Skip recs without a DB id (fixture not found)
        recommendations.append(
            Recommendation(
                id=db_id,
                fixture_id=rec.get("fixture_id", ""),
                fixture_name=rec.get("fixture_name", ""),
                kickoff_utc=str(rec.get("kickoff_utc", "")),
                player_name=rec.get("player_name", ""),
                player_id=rec.get("player_id"),
                team=rec.get("team", ""),
                market_type=rec.get("market_type", "goalscorer"),
                fair_odds=rec.get("fair_odds", 0.0),
                best_bookmaker=rec.get("best_bookmaker", ""),
                best_odds=rec.get("market_odds", 0.0),
                edge=rec.get("edge", 0.0),
                classification=rec.get("classification", "NO_VALUE"),
                confidence=rec.get("confidence", 0.5),
                explanation=rec.get("explanation", {}),
                status=status_map.get(db_id, RecommendationStatus.PENDING),
                xg_source=rec.get("xg_source"),
                is_pen_taker=rec.get("is_pen_taker", False) or False,
                supersub_market_type=rec.get("market_type"),
                bet_type=rec.get("bet_type"),
                **badge_by_ext.get(rec.get("fixture_id", ""), {}),
            )
        )

    return RecommendationsResponse(
        date=str(effective_date),
        count=len(recommendations),
        recommendations=recommendations,
        error=error_msg,
        total=len(recommendations),
        page=1,
        page_size=50,
        pages=1,
    )


@router.get("/recommendations/expired", response_model=RecommendationsResponse)
async def get_expired_recommendations(
    db: Annotated[AsyncSession, Depends(get_db)],
    target_date: Annotated[date | None, Query(description="Date for expired recs (default: view-all)")] = None,
    page: Annotated[int, Query(ge=1, description="Page number (view-all only)")] = 1,
    page_size: Annotated[int, Query(ge=1, le=200, description="Items per page (view-all only)")] = 50,
) -> RecommendationsResponse:
    """Get expired recommendations for a given date (past kickoff)."""
    # ── View All mode (no target_date) ─────────────────────────────────
    if target_date is None:
        filters = [RecommendationModel.status == "expired"]

        base_query = (
            select(RecommendationModel, FixtureModel)
            .join(FixtureModel, RecommendationModel.fixture_id == FixtureModel.id)
            .where(*filters)
        )

        count_result = await db.execute(
            select(func.count()).select_from(base_query.subquery())
        )
        total = count_result.scalar() or 0

        result = await db.execute(
            base_query
            .order_by(FixtureModel.kickoff_utc.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = result.all()

        bzz_teams_exp = await _batch_player_teams(db, [rec.player_name for rec, _ in rows])
        badge_map = await badge_fields_for_fixtures(db, [fix for _, fix in rows])

        recommendations = [
            Recommendation(
                id=rec.id,
                fixture_id=fix.external_id,
                fixture_name=f"{fix.home_team} vs {fix.away_team}",
                kickoff_utc=fix.kickoff_utc.isoformat(),
                player_name=rec.player_name,
                player_id=rec.player_id,
                team=_resolve_team(rec.player_name, fix.home_team, fix.away_team, bzz_teams_exp, rec.explanation or {}),
                market_type=rec.market_type,
                fair_odds=rec.fair_odds,
                best_bookmaker=rec.best_bookmaker,
                best_odds=rec.best_odds,
                edge=rec.edge,
                classification=rec.classification,
                confidence=rec.confidence,
                explanation=rec.explanation or {},
                status=rec.status,
                decided_utc=rec.decided_utc.isoformat() if rec.decided_utc else None,
                xg_source=rec.xg_source,
                is_pen_taker=getattr(rec, "is_pen_taker", False) or False,
                supersub_market_type=rec.market_type.value if rec.market_type else None,
                bet_type=getattr(rec, "bet_type", None),
                **badge_map[fix.id],
            )
            for rec, fix in rows
        ]
        pages_count = max(1, ceil(total / page_size))
        return RecommendationsResponse(
            recommendations=recommendations,
            total=total,
            page=page,
            page_size=page_size,
            pages=pages_count,
        )
    # ── Date mode (existing behaviour) ─────────────────────────────────
    effective_date = target_date
    day_start = datetime.combine(effective_date, datetime.min.time(), tzinfo=UTC)
    day_end = datetime.combine(effective_date, datetime.max.time(), tzinfo=UTC)

    result = await db.execute(
        select(RecommendationModel, FixtureModel)
        .join(FixtureModel, RecommendationModel.fixture_id == FixtureModel.id)
        .where(
            RecommendationModel.status == "expired",
            FixtureModel.kickoff_utc >= day_start,
            FixtureModel.kickoff_utc <= day_end,
        )
        .order_by(FixtureModel.kickoff_utc.asc())
    )
    rows = result.all()
    badge_map = await badge_fields_for_fixtures(db, [fix for _, fix in rows])

    recommendations = [
        Recommendation(
            id=rec.id,
            fixture_id=fix.external_id,
            fixture_name=f"{fix.home_team} vs {fix.away_team}",
            kickoff_utc=fix.kickoff_utc.isoformat(),
            player_name=rec.player_name,
            player_id=rec.player_id,
            team="",
            market_type=rec.market_type,
            fair_odds=rec.fair_odds,
            best_bookmaker=rec.best_bookmaker,
            best_odds=rec.best_odds,
            edge=rec.edge,
            classification=rec.classification,
            confidence=rec.confidence,
            explanation=rec.explanation or {},
            status=rec.status,
            decided_utc=rec.decided_utc.isoformat() if rec.decided_utc else None,
            xg_source=rec.xg_source,
            is_pen_taker=getattr(rec, "is_pen_taker", False) or False,
            supersub_market_type=rec.market_type.value if rec.market_type else None,
            bet_type=getattr(rec, "bet_type", None),
            **badge_map[fix.id],
        )
        for rec, fix in rows
    ]
    return RecommendationsResponse(recommendations=recommendations, error=None)


@router.get("/recommendations/{recommendation_id}")
async def get_recommendation_detail(
    recommendation_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Get detailed information about a specific recommendation."""
    result = await db.execute(
        select(RecommendationModel).where(RecommendationModel.id == recommendation_id)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="Recommendation not found")

    return {
        "id": rec.id,
        "fixture_id": rec.fixture_id,
        "player_name": rec.player_name,
        "market_type": rec.market_type,
        "fair_odds": rec.fair_odds,
        "best_bookmaker": rec.best_bookmaker,
        "best_odds": rec.best_odds,
        "edge": rec.edge,
        "classification": rec.classification,
        "confidence": rec.confidence,
        "explanation": rec.explanation,
        "status": rec.status,
        "result": rec.result,
        "pnl": rec.pnl,
        "generated_utc": str(rec.generated_utc) if rec.generated_utc else None,
        "decided_utc": str(rec.decided_utc) if rec.decided_utc else None,
        "settled_utc": str(rec.settled_utc) if rec.settled_utc else None,
    }


# ── PATCH: Approve / Reject / Record Result ──────────────────────


class RecommendationUpdate(BaseModel):
    """Update a recommendation's status or result."""

    status: str | None = None  # approved, rejected, executed
    result: str | None = None  # won, lost, void, push
    stake: float | None = None  # stake amount (for bankroll tracking)
    operator_notes: str | None = None


class RecommendationUpdateResponse(BaseModel):
    id: int
    status: str
    result: str | None
    pnl: float | None
    decided_utc: str | None
    settled_utc: str | None


@router.patch("/recommendations/{recommendation_id}", response_model=RecommendationUpdateResponse)
@limiter.limit("30/minute")
async def update_recommendation(
    request: Request,
    recommendation_id: int,
    body: RecommendationUpdate,
    db: AsyncSession = Depends(get_db),
):
    """
    Update a recommendation: approve/reject or record result.

    - Set status to 'approved' or 'rejected' to decide on a bet.
    - Set result to 'won' or 'lost' to settle and compute P&L.
    - Optionally provide stake for bankroll tracking.
    """
    result = await db.execute(
        select(RecommendationModel).where(RecommendationModel.id == recommendation_id)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="Recommendation not found")

    now = datetime.now(UTC)

    # Update status (approve/reject)
    if body.status:
        valid_statuses = {"pending", "approved", "rejected", "executed", "expired"}
        if body.status not in valid_statuses:
            raise HTTPException(status_code=400, detail=f"Invalid status: {body.status}")
        rec.status = body.status
        rec.decided_utc = now

        # When approving with a stake, record in bankroll
        if body.status in ("approved", "executed") and body.stake and body.stake > 0:
            await _record_bet_placed(db, rec, body.stake, now)

    # Update operator notes
    if body.operator_notes is not None:
        rec.operator_notes = body.operator_notes

    # Record result (settle the bet)
    if body.result:
        valid_results = {"won", "lost", "void", "push"}
        if body.result not in valid_results:
            raise HTTPException(status_code=400, detail=f"Invalid result: {body.result}")

        rec.result = body.result
        rec.settled_utc = now

        # Compute P&L
        stake = body.stake or 10.0  # Default to 10€ if no stake provided
        if body.result == "won":
            rec.pnl = round(stake * (rec.best_odds - 1), 2)
        elif body.result == "lost":
            rec.pnl = round(-stake, 2)
        else:  # void, push
            rec.pnl = 0.0

        # Record settlement in bankroll
        await _record_bet_settled(db, rec, stake, now)

    await db.commit()
    await db.refresh(rec)

    return RecommendationUpdateResponse(
        id=rec.id,
        status=rec.status,
        result=rec.result,
        pnl=rec.pnl,
        decided_utc=str(rec.decided_utc) if rec.decided_utc else None,
        settled_utc=str(rec.settled_utc) if rec.settled_utc else None,
    )


async def _get_current_balance(db: AsyncSession) -> float:
    """Get the current bankroll balance."""
    result = await db.execute(
        select(BankrollEntry).order_by(BankrollEntry.transacted_utc.desc()).limit(1)
    )
    latest = result.scalar_one_or_none()
    return latest.balance_after if latest else 0.0


async def _record_bet_placed(
    db: AsyncSession,
    rec: RecommendationModel,
    stake: float,
    now: datetime,
) -> None:
    """Record a bet placement in the bankroll."""
    balance = await _get_current_balance(db)
    entry = BankrollEntry(
        entry_type="bet_placed",
        amount=-stake,
        balance_after=round(balance - stake, 2),
        recommendation_id=rec.id,
        stake=stake,
        notes=f"{rec.player_name} {rec.market_type} @{rec.best_odds}",
        transacted_utc=now,
    )
    db.add(entry)
    await db.flush()


async def _record_bet_settled(
    db: AsyncSession,
    rec: RecommendationModel,
    stake: float,
    now: datetime,
) -> None:
    """Record a bet settlement in the bankroll."""
    balance = await _get_current_balance(db)

    if rec.result == "won":
        amount = round(stake * rec.best_odds, 2)  # Return stake + profit
    elif rec.result == "lost":
        amount = 0.0  # Already deducted at placement
    else:  # void, push
        amount = stake  # Return stake

    entry = BankrollEntry(
        entry_type="bet_settled",
        amount=amount,
        balance_after=round(balance + amount, 2),
        recommendation_id=rec.id,
        stake=stake,
        notes=f"{rec.result}: {rec.player_name} pnl={rec.pnl}",
        transacted_utc=now,
    )
    db.add(entry)
    await db.flush()
