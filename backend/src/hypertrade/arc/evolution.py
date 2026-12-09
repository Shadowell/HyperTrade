"""Hourly Paper diagnostics -> evidence-bound AVO work, with durable scheduling and memory."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select

from hypertrade.arc.attribution import attribution_report, collect_attribution
from hypertrade.arc.baseline_feasibility import (
    MIN_WINDOW_DAYS,
    baseline_verdict,
    failure_fingerprint,
    fit_windows_to_history,
    infeasibility,
    policy_warmup_bars,
)
from hypertrade.arc.contracts import (
    RULE_TWEAK_PROVIDER,
    ARCBudgetV1,
    ARCCandidateAttemptV1,
    ARCGoalV1,
    ARCSuccessCriteriaV1,
    ChatProviderName,
    PaperFeedbackPolicyV1,
    ResearchWindowsV1,
)
from hypertrade.arc.controller import ARCController
from hypertrade.arc.evolution_continuation import ContinuationLedger, readiness
from hypertrade.arc.evolution_diagnostics import (
    blocked_data_diagnostic,
    snapshot_contract_unverified,
    upstream_read_unavailable,
)
from hypertrade.arc.evolution_models import (
    _CYCLE_HAS_DIAGNOSTICS_CACHE,
    _CYCLE_VIEW_CACHE,
    _CYCLE_VIEW_CACHE_MAX_ENTRIES,
    _EVOLUTION_CACHE_LOCK,
    _FORWARD_OUTCOMES_CACHE,
    _STATUS_SNAPSHOT_CACHE,
    EvolutionContinuation,
    EvolutionControl,
    EvolutionCycle,
    invalidate_evolution_caches,
    resolve_evolution_engine,
)
from hypertrade.arc.feedback import _timeframe_seconds, collect_windows
from hypertrade.arc.forward_outcomes import ForwardOutcomeLedger
from hypertrade.arc.relay_seats import relay_seats
from hypertrade.arc.rule_tweak import exploration_plan_for_policy
from hypertrade.arc.runtime_journal import failure_text, record_runtime_error
from hypertrade.arc.short_horizon import (
    LONG_MEASUREMENT,
    collect_observed_long_window,
    collect_short_horizon,
    verify_short_trigger,
)
from hypertrade.arc.store import (
    get_controller,
    load_development_memory_records,
    load_projection,
    research_lock,
)
from hypertrade.arc.universe import declared_symbols, normalize_symbols
from hypertrade.db import ArcMission, Database
from hypertrade.memory.service import MemoryService
from hypertrade.targets.read_ports import SnapshotContractError, read_ports
from hypertrade.targets.registry import (
    MarketTargetUnavailable,
    active_market_target_id,
    adapter_for_target,
    get_market_target,
)

_DEFAULT_LOAD_PROJECTION = load_projection


class ResearchDirectionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    priority: list[Literal["signal_period", "risk_exit", "filter_sizing"]]
    use_history: bool = False
    key_votes: dict[str, int] = Field(default_factory=dict, max_length=256)

    @field_validator("priority")
    @classmethod
    def complete_order(cls, value: list[Any]) -> list[Any]:
        if value and (len(value) != 3 or len(set(value)) != 3):
            raise ValueError("research policy requires three distinct directions")
        return value


class EvolutionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    proactive_enabled: bool = False
    # Launch exploration: a parent with launch_days complete days may receive variants even
    # when the full 7+7 evidence is missing. Off by default, so scans behave as before.
    launch_enabled: bool = False
    launch_days: int = Field(default=7, ge=0, le=14)
    # Cheap deterministic researcher for launch/proactive exploration missions.
    exploration_provider: Literal["research", "rule_tweak"] = "research"
    research_direction_policy: ResearchDirectionPolicy | None = None
    exploration_cooldown_hours: int = Field(default=24, ge=1, le=720)
    emergency_enabled: bool = True
    observed_gap_fallback_enabled: bool = True
    emergency_days: int = Field(default=3, ge=3, le=5)
    emergency_min_trades: int = Field(default=10, ge=10, le=10000)
    emergency_drawdown_pp: Decimal = Field(default=Decimal("15"), gt=0, le=100)
    # Which registered market target the loop runs against; resolves through
    # hypertrade.targets so swapping platforms is configuration, not code.
    target_id: str = Field(default="bitpro", pattern=r"^[a-z][a-z0-9_-]{1,63}$")
    max_research_per_day: int = Field(default=4, ge=1, le=100)
    max_research_total: int | None = Field(default=None, ge=1)
    paper_review_mode: Literal["human", "agent"] = "human"
    # "basic" lets a candidate that fails the strict final gate reach Paper review when
    # it is not clearly worse than its same-window parent; "strict" keeps the full gate.
    paper_admission: Literal["strict", "basic"] = "strict"
    # Provider for loop-created research; tasks freeze it at creation.
    research_provider: ChatProviderName = "codex"
    paper_criteria: ARCSuccessCriteriaV1 = Field(
        default_factory=lambda: ARCSuccessCriteriaV1(
            min_oos_net_return=Decimal("1E-8"),
            min_oos_sharpe=Decimal(0),
            max_drawdown=Decimal(".2"),
            min_trades=30,
            required_validation_policy="arc_windowed_v1",
        )
    )
    interval_minutes: int = Field(default=60, ge=15, le=1440)
    strategy_ids: list[int | str] = Field(default_factory=list, max_length=50)

    @field_validator("strategy_ids", mode="before")
    @classmethod
    def reject_boolean_strategy_ids(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)):
            if any(isinstance(item, bool) for item in value):
                raise ValueError("strategy_ids must not contain booleans")
            if any(type(item) not in (int, str) for item in value):
                raise ValueError("strategy_ids must contain integers or strings")
        return value

    threshold_pp: Decimal = Field(default=Decimal("10"), gt=0, le=100)
    # benchmark_relative compares each strategy's 7+7 move against its own
    # symbol's buy-and-hold over the same halves; absolute keeps the legacy
    # raw comparison. Benchmark failures fall back to absolute and are
    # annotated in the window payload.
    degradation_basis: Literal["benchmark_relative", "absolute"] = "benchmark_relative"
    # Offline meta-tuning: advisory receipts by default (meta_tuning_enabled),
    # bounded auto-apply of the threshold step only when explicitly authorized.
    meta_tuning_enabled: bool = True
    meta_tuning_auto_apply: bool = False
    min_trades: int = Field(default=30, ge=1, le=10000)
    cooldown_hours: int = Field(default=24, ge=24, le=720)
    max_active_research: int = Field(default=20, ge=1, le=50)
    max_candidates: int = Field(default=3, ge=1, le=10)
    max_model_calls: int = Field(default=20, ge=3, le=50)
    max_backtests: int = Field(default=8, ge=3, le=30)
    paper_capital: Decimal = Field(default=Decimal("100"), gt=0, le=10000)
    auto_approve_paper: bool = False
    # Per-change ablation of forward losers (lost_futility / lost_exam): development-window
    # backtests only, with their own daily cap that never uses the daily research quota.
    ablation_enabled: bool = True
    ablation_max_backtests_per_day: int = Field(default=6, ge=1, le=60)
    ablation_max_backtests_per_loser: int = Field(default=6, ge=3, le=6)


LAUNCH_MEASUREMENT = "launch_exploration"

# Named operator presets merged over the active config; default EvolutionConfig()
# field values stay unchanged for backward-compatible tests and deployments.
EVOLUTION_PRESETS: dict[str, dict[str, Any]] = {
    "production_3slot": {
        "enabled": True,
        "launch_enabled": True,
        "launch_days": 0,
        "exploration_provider": "rule_tweak",
        "exploration_cooldown_hours": 2,
        "paper_admission": "basic",
        "paper_review_mode": "agent",
        "max_research_per_day": 32,
        "max_candidates": 3,
    }
}


def effective_validation_criteria(
    criteria: ARCSuccessCriteriaV1,
    *,
    validation_days: int,
    timeframe: str,
) -> ARCSuccessCriteriaV1:
    """Scale validation min_trades proportionally for shortened windows or coarse timeframes."""
    tf = timeframe.strip().upper()
    if validation_days >= 60 and tf not in {"4H", "6H", "12H", "1D", "1W"}:
        return criteria.model_copy(deep=True)
    scaled = round(criteria.min_trades * min(1.0, max(0, validation_days) / 60.0))
    if tf in {"4H", "6H", "12H"}:
        scaled = max(3, scaled // 2)
    elif tf in {"1D", "1W"} and scaled > 10:
        scaled = max(5, scaled // 3)
    min_trades = min(criteria.min_trades, max(3, scaled))
    return criteria.model_copy(update={"min_trades": min_trades}, deep=True)

# BitPro's verified-backtest contract: at most 1,000,000 bars per snapshot, 100,000 per
# symbol, plus a fixed 500-bar warmup.
BITPRO_MAX_TOTAL_BARS = 1_000_000
BITPRO_MAX_BARS_PER_SYMBOL = 100_000
BITPRO_WARMUP_BARS = 500
MIN_RESEARCH_WINDOW_DAYS = MIN_WINDOW_DAYS


def launch_observation(
    config: EvolutionConfig, snapshot: dict[str, Any], now: datetime
) -> dict[str, Any] | None:
    """Exploration evidence for a long-running parent whose full window is unavailable."""
    if not config.launch_enabled:
        return None
    session = snapshot.get("session")
    started_at = session.get("started_at") if isinstance(session, dict) else None
    if not isinstance(started_at, str) or not started_at.strip():
        return None
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if config.launch_days > 0 and day_start < started + timedelta(days=config.launch_days):
        return None
    if now.astimezone(UTC) < started:
        return None
    return {
        "triggered": False,
        "measurement": LAUNCH_MEASUREMENT,
        "launch_days": config.launch_days,
        "session_started_at": started.isoformat(),
        "session_complete_days": max(0, (day_start - started).days),
        "trade_count": snapshot.get("trade_count"),
        "receipts": [],
    }


def research_windows_for(
    symbol_count: int, timeframe: str, *, as_of: date, warmup_bars: int | None = None
) -> ResearchWindowsV1:
    """Fit research windows inside BitPro's sealed-backtest bounds.

    `warmup_bars` is what a sealed snapshot of the parent carries before the window (BitPro's
    `baseline_backtest.warmup_policy_bars`); without it the 500-bar floor is assumed.
    """
    default = ResearchWindowsV1(as_of=as_of)
    seconds = _timeframe_seconds(timeframe)
    if seconds is None or seconds >= 86400:
        return default
    bars_per_day = 86400 // seconds
    per_symbol = min(BITPRO_MAX_BARS_PER_SYMBOL, BITPRO_MAX_TOTAL_BARS // max(1, symbol_count))
    # One extra bar covers the inclusive window boundary.
    max_days = (per_symbol - (warmup_bars or BITPRO_WARMUP_BARS) - 1) // bars_per_day
    if max_days >= default.development_days and max_days >= default.validation_days:
        return default
    if max_days < MIN_RESEARCH_WINDOW_DAYS:
        raise ValueError("research_window_exceeds_backtest_bounds")
    return ResearchWindowsV1(
        as_of=as_of,
        development_days=min(default.development_days, max_days),
        validation_days=min(default.validation_days, max_days),
    )


def research_windows_for_parent(
    symbol_count: int, timeframe: str, *, as_of: date, variant_policy: Any
) -> ResearchWindowsV1:
    """The research windows of one parent: inside BitPro's bar bounds, and no longer than the
    history of its youngest symbol allows (a recently listed symbol gets shorter windows).

    The scan and the mission context both call this with the same variant policy, so the parent
    that passed the scan is researched on exactly the windows the scan judged.
    """
    windows = research_windows_for(
        symbol_count, timeframe, as_of=as_of, warmup_bars=policy_warmup_bars(variant_policy)
    )
    return fit_windows_to_history(windows, baseline_verdict(variant_policy), timeframe=timeframe)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def relay_seat_demand(
    diagnostics: list[dict[str, Any]], budget: dict[str, Any], config: EvolutionConfig
) -> dict[str, Any] | None:
    """How many BitPro variant seats wait for candidates, against what is left of today's budget.

    Read-only visibility for the operator: if open seats keep exceeding what the daily research
    budget can produce, the budget (a deliberate cost cap) is what limits evolution speed.
    """
    rows = [d["relay_seats"] for d in diagnostics if isinstance(d.get("relay_seats"), dict)]
    if not rows:
        return None
    left = max(0, int(budget.get("period_limit", 0)) - int(budget.get("period_used", 0)))
    return {
        "parents_reporting_seats": len(rows),
        "seats_total": sum(row["total"] for row in rows),
        "seats_used": sum(row["used"] for row in rows),
        "seats_free": sum(row["free"] for row in rows),
        "candidates_queued": sum(row["queued"] for row in rows),
        "seats_open": sum(row["open"] for row in rows),
        "missions_left_today": left,
        "max_candidates_per_mission": config.max_candidates,
    }


def source_capital(config: Any) -> Decimal:
    """The running strategy's own capital; research never substitutes a global value."""
    raw = config.get("initial_capital") if isinstance(config, dict) else None
    try:
        capital = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        capital = Decimal("NaN")
    if raw is None or isinstance(raw, bool) or not capital.is_finite():
        raise ValueError("原策略资金缺失或无效，不能建立同资金比较基线")
    if not Decimal(0) < capital <= Decimal(10000):
        raise ValueError("原策略资金超出研究支持范围")
    return capital


def baseline_config(source: dict[str, Any], capital: Decimal) -> dict[str, Any]:
    config = source.get("config") or {}
    if not isinstance(config, dict):
        raise ValueError("原策略配置格式不可复现")

    def check(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if any(
                    word in str(key).lower()
                    for word in ("secret", "password", "token", "api_key", "credential", "cookie")
                ):
                    raise ValueError("原策略配置含认证字段，不能送入研究上下文")
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)

    operational = {
        "paper_instance_id",
        "paper_strategy_version",
        "paper_config_version",
        "paper_configured_at",
        "initial_capital",
        "initial_equity",
    }
    result = {k: v for k, v in config.items() if not k.startswith("_") and k not in operational}
    check(result)
    if len(json.dumps(result, allow_nan=False)) > 20000:
        raise ValueError("原策略配置超过可审计上下文范围")
    result.update(
        is_paper_trading=True,
        initial_capital=float(capital),
        _prefer_db_script=True,
        _db_script=True,
        strategy_source="db_script",
        script_content_source="db",
        ai_generated=True,
    )
    return result


def strategy_symbols(snapshot: dict[str, Any]) -> list[str]:
    """All normalized symbols of a running strategy (empty when unreadable)."""
    try:
        return normalize_symbols(snapshot.get("strategy", {}).get("symbols", []))
    except (ValueError, TypeError):
        return []


def target_symbols(snapshot: dict[str, Any], *, bitpro: bool) -> list[str]:
    if bitpro:
        return strategy_symbols(snapshot)
    values = (snapshot.get("strategy") or {}).get("symbols") or []
    if not isinstance(values, (list, tuple)):
        raise ValueError("目标标的证据格式无效")
    symbols = [str(value).strip() for value in values]
    if not symbols or any(not value or len(value) > 128 for value in symbols):
        raise ValueError("目标标的证据缺失")
    return list(dict.fromkeys(symbols))


def cycle_view(row: EvolutionCycle, *, compact: bool = False) -> dict[str, Any]:
    payload = dict(row.payload_json)
    if compact:
        raw_diagnostics = payload.pop("diagnostics", None)
        if isinstance(raw_diagnostics, list):
            by_status: dict[str, int] = {}
            for item in raw_diagnostics:
                status = (
                    str(item.get("status") or "unknown") if isinstance(item, dict) else "unknown"
                )
                by_status[status] = by_status.get(status, 0) + 1
            payload["diagnostics_summary"] = {
                "count": len(raw_diagnostics),
                "by_status": by_status,
            }
    return {
        "id": row.id,
        "status": row.status,
        "created_at": row.created_at.isoformat(),
        "payload": payload,
    }


logger = logging.getLogger(__name__)


def _heal_bitpro_fallback(
    sid: int | str,
    snapshot: dict[str, Any],
    ports: Any,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    # A missing observation window is not degradation evidence. Keep the
    # diagnostic unavailable; the regular ARC path will resume when its own
    # source, cost and window gates pass. Scanning must not fabricate a child.
    return None


_STATUS_CACHE_TTL_SEC = 5.0
_FORWARD_OUTCOMES_CACHE_TTL_SEC = 15.0


def _status_db_watermark(session: Any) -> tuple[Any, ...]:
    """Cross-process DB watermark so worker/API commits invalidate local status snapshots."""
    row = session.execute(
        select(
            select(func.count()).select_from(ArcMission).scalar_subquery(),
            select(func.coalesce(func.sum(ArcMission.revision), 0)).scalar_subquery(),
            select(func.coalesce(func.sum(ArcMission.event_count), 0)).scalar_subquery(),
            select(func.max(ArcMission.updated_at)).scalar_subquery(),
            select(func.count()).select_from(EvolutionCycle).scalar_subquery(),
            select(func.max(EvolutionCycle.updated_at)).scalar_subquery(),
            select(func.count()).select_from(EvolutionContinuation).scalar_subquery(),
            select(func.max(EvolutionContinuation.updated_at)).scalar_subquery(),
        )
    ).one()
    return tuple(v.isoformat() if hasattr(v, "isoformat") else v for v in row)


def _copy_cycle_view(view: dict[str, Any]) -> dict[str, Any]:
    return {**view, "payload": dict(view.get("payload") or {})}


def _copy_status_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        **snapshot,
        "config": dict(snapshot["config"]),
        "cycles": [_copy_cycle_view(item) for item in snapshot["cycles"]],
        "continuations": list(snapshot["continuations"]),
    }


class EvolutionService:
    def __init__(self, db: Database, client: Any = None):
        self.db = db
        self.client = client
        self._client_target_id: str | None = None

    def _load_cycle_views(
        self, session: Any, *, engine: Any, compact: bool, bounded_limit: int
    ) -> list[dict[str, Any]]:
        meta_rows = session.execute(
            select(
                EvolutionCycle.id,
                EvolutionCycle.status,
                EvolutionCycle.created_at,
                EvolutionCycle.updated_at,
            )
            .where(EvolutionCycle.status.not_in(["budget_admitted", "budget_denied"]))
            .order_by(EvolutionCycle.created_at.desc())
            .limit(bounded_limit)
        ).all()
        if not meta_rows:
            return []

        meta_items = [
            (cid, status_val, str(updated_at or created_at))
            for cid, status_val, created_at, updated_at in meta_rows
        ]
        rows_by_id: dict[str, EvolutionCycle] = {}
        has_diag_by_key: dict[tuple[str, str, str], bool] = {}

        if compact:
            missing_diag_ids: list[str] = []
            if engine is not None:
                with _EVOLUTION_CACHE_LOCK:
                    diag_cache = _CYCLE_HAS_DIAGNOSTICS_CACHE.get(engine)
                    for d_key in meta_items:
                        if diag_cache is not None and d_key in diag_cache:
                            diag_cache.move_to_end(d_key)
                            has_diag_by_key[d_key] = diag_cache[d_key]
                        else:
                            missing_diag_ids.append(d_key[0])
            else:
                missing_diag_ids = [d_key[0] for d_key in meta_items]

            if missing_diag_ids:
                unique_diag_ids = list(dict.fromkeys(missing_diag_ids))
                for row in session.scalars(
                    select(EvolutionCycle).where(EvolutionCycle.id.in_(unique_diag_ids))
                ).all():
                    rows_by_id[row.id] = row
                computed_diag: list[tuple[tuple[str, str, str], bool]] = []
                for d_key in meta_items:
                    if d_key in has_diag_by_key:
                        continue
                    cycle_row = rows_by_id.get(d_key[0])
                    raw_diag = (
                        (cycle_row.payload_json or {}).get("diagnostics")
                        if cycle_row is not None
                        else None
                    )
                    has_diag = bool(isinstance(raw_diag, list) and len(raw_diag) > 0)
                    has_diag_by_key[d_key] = has_diag
                    computed_diag.append((d_key, has_diag))
                if engine is not None and computed_diag:
                    with _EVOLUTION_CACHE_LOCK:
                        diag_cache = _CYCLE_HAS_DIAGNOSTICS_CACHE.get(engine)
                        if diag_cache is None:
                            diag_cache = OrderedDict()
                            _CYCLE_HAS_DIAGNOSTICS_CACHE[engine] = diag_cache
                        for d_key, has_diag in computed_diag:
                            diag_cache[d_key] = has_diag
                            diag_cache.move_to_end(d_key)
                        while len(diag_cache) > _CYCLE_VIEW_CACHE_MAX_ENTRIES:
                            diag_cache.popitem(last=False)

        specs: list[tuple[str, bool, tuple[str, str, str, bool]]] = []
        nonempty_kept = 0
        for cid, status_val, stamp in meta_items:
            if not compact:
                use_compact = False
            elif has_diag_by_key.get((cid, status_val, stamp), False) and nonempty_kept < 2:
                use_compact = False
                nonempty_kept += 1
            else:
                use_compact = True
            specs.append((cid, use_compact, (cid, status_val, stamp, use_compact)))

        views_by_key: dict[tuple[str, str, str, bool], dict[str, Any]] = {}
        missing: list[tuple[str, bool, tuple[str, str, str, bool]]] = []
        if engine is not None:
            with _EVOLUTION_CACHE_LOCK:
                engine_cache = _CYCLE_VIEW_CACHE.get(engine)
                if engine_cache is not None:
                    for cid, use_compact, c_key in specs:
                        cached = engine_cache.get(c_key)
                        if cached is not None:
                            engine_cache.move_to_end(c_key)
                            views_by_key[c_key] = cached
                        else:
                            missing.append((cid, use_compact, c_key))
                else:
                    missing = list(specs)
        else:
            missing = list(specs)

        if missing:
            unfetched_ids = list(
                dict.fromkeys(cid for cid, _, _ in missing if cid not in rows_by_id)
            )
            if unfetched_ids:
                for row in session.scalars(
                    select(EvolutionCycle).where(EvolutionCycle.id.in_(unfetched_ids))
                ).all():
                    rows_by_id[row.id] = row
            computed: list[tuple[tuple[str, str, str, bool], dict[str, Any]]] = []
            for cid, use_compact, c_key in missing:
                cycle_row = rows_by_id.get(cid)
                if cycle_row is None:
                    continue
                view = cycle_view(cycle_row, compact=use_compact)
                views_by_key[c_key] = view
                computed.append((c_key, view))
            if engine is not None and computed:
                with _EVOLUTION_CACHE_LOCK:
                    engine_cache = _CYCLE_VIEW_CACHE.get(engine)
                    if engine_cache is None:
                        engine_cache = OrderedDict()
                        _CYCLE_VIEW_CACHE[engine] = engine_cache
                    for c_key, view in computed:
                        engine_cache[c_key] = view
                        engine_cache.move_to_end(c_key)
                    while len(engine_cache) > _CYCLE_VIEW_CACHE_MAX_ENTRIES:
                        engine_cache.popitem(last=False)

        return [
            _copy_cycle_view(views_by_key[c_key])
            for _, _, c_key in specs
            if c_key in views_by_key
        ]

    def status(self, *, compact: bool = False, cycles_limit: int = 20) -> dict[str, Any]:
        from hypertrade.arc.research_budget import budget_status

        bounded_limit = max(1, min(int(cycles_limit), 20))
        engine = resolve_evolution_engine(self.db)
        now_utc = datetime.now(UTC)
        with self.db.session() as session:
            row = session.get(EvolutionControl, "global")
            revision = row.revision if row else 0
            status_key = (int(revision), bool(compact), bounded_limit, now_utc.date().isoformat())
            db_watermark = _status_db_watermark(session) if engine is not None else ()
            if engine is not None:
                now_mono = time.monotonic()
                with _EVOLUTION_CACHE_LOCK:
                    engine_snapshots = _STATUS_SNAPSHOT_CACHE.get(engine)
                    if engine_snapshots is not None:
                        cached_entry = engine_snapshots.get(status_key)
                        if cached_entry is not None:
                            cached_at, cached_watermark, cached_snapshot = cached_entry
                            if (
                                cached_watermark == db_watermark
                                and 0.0 <= (now_mono - cached_at) < _STATUS_CACHE_TTL_SEC
                            ):
                                return _copy_status_snapshot(cached_snapshot)
                            engine_snapshots.pop(status_key, None)

            config_model = EvolutionConfig.model_validate(row.config_json if row else {})
            cycles = self._load_cycle_views(
                session, engine=engine, compact=compact, bounded_limit=bounded_limit
            )
            snapshot = {
                "config": config_model.model_dump(mode="json"),
                "budget": budget_status(
                    self.db,
                    config_model,
                    now_utc,
                ),
                "revision": revision,
                "cycles": cycles,
                "continuations": ContinuationLedger(self.db).view(),
            }
        if engine is not None:
            with _EVOLUTION_CACHE_LOCK:
                engine_snapshots = _STATUS_SNAPSHOT_CACHE.setdefault(engine, {})
                engine_snapshots[status_key] = (
                    time.monotonic(),
                    db_watermark,
                    _copy_status_snapshot(snapshot),
                )
        return snapshot

    def forward_outcomes_summary(self) -> dict[str, Any]:
        """Ledger aggregate for the evolution page; failures stay on the page, not raised.

        Kept out of ``status()`` because the research scan calls that several times per
        cycle and never reads this telemetry.
        """
        engine = resolve_evolution_engine(self.db)
        if engine is not None:
            now_mono = time.monotonic()
            with _EVOLUTION_CACHE_LOCK:
                cached = _FORWARD_OUTCOMES_CACHE.get(engine)
                if cached is not None:
                    cached_at, cached_summary = cached
                    if 0.0 <= (now_mono - cached_at) < _FORWARD_OUTCOMES_CACHE_TTL_SEC:
                        return dict(cached_summary)
        try:
            summary = ForwardOutcomeLedger(self.db).summary()
            if engine is not None and isinstance(summary, dict) and "error" not in summary:
                with _EVOLUTION_CACHE_LOCK:
                    _FORWARD_OUTCOMES_CACHE[engine] = (time.monotonic(), dict(summary))
            return summary
        except Exception as exc:  # Read-only telemetry must never take the page down.
            return {"error": failure_text(exc)[:200]}

    def configure(self, config: EvolutionConfig, *, revision: int, actor: str) -> dict[str, Any]:
        try:
            profile = get_market_target(config.target_id).profile
        except MarketTargetUnavailable as exc:
            raise ValueError(str(exc)) from exc
        if profile.strategy_id_format == "integer":
            normalized_ids: list[int | str] = []
            for value in config.strategy_ids:
                if type(value) is int and value > 0:
                    normalized_ids.append(value)
                elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value):
                    normalized_ids.append(int(value))
                else:
                    raise ValueError("策略ID必须为正整数")
            config.strategy_ids = normalized_ids
        elif any(
            not isinstance(x, str) or not x.strip() or len(x) > 128 for x in config.strategy_ids
        ):
            raise ValueError("目标策略ID必须为非空字符串")
        with research_lock("evolution-control") as owner:
            if owner is None:
                raise ValueError("配置正在更新，请刷新后重试")
            with self.db.session() as session:
                row = session.get(EvolutionControl, "global", with_for_update=True)
                if revision != (row.revision if row else 0):
                    raise ValueError("配置已变化，请刷新后重试")
                if row is None:
                    row = EvolutionControl(id="global", revision=0)
                    session.add(row)
                row.config_json = config.model_dump(mode="json")
                row.revision += 1
                row.updated_by = actor
        invalidate_evolution_caches(self.db)
        return self.status()

    def apply_preset(self, preset_name: str, *, actor: str) -> dict[str, Any]:
        """Merge a named preset onto the active config at the current revision."""
        preset = EVOLUTION_PRESETS.get(preset_name)
        if preset is None:
            raise ValueError(f"unknown evolution preset: {preset_name}")
        state = self.status()
        merged = EvolutionConfig.model_validate({**state["config"], **preset})
        return self.configure(merged, revision=state["revision"], actor=actor)

    def ensure_bootstrap_preset(self, preset_name: str) -> dict[str, Any] | None:
        """Apply a preset once at startup only when no global EvolutionControl row exists."""
        if preset_name not in EVOLUTION_PRESETS:
            raise ValueError(f"unknown evolution preset: {preset_name}")
        with self.db.session() as session:
            if session.get(EvolutionControl, "global") is not None:
                return None
        try:
            return self.apply_preset(preset_name, actor="system:bootstrap")
        except ValueError:
            with self.db.session() as session:
                if session.get(EvolutionControl, "global") is not None:
                    return None
            raise

    def queue_preview(self) -> dict[str, Any]:
        state = self.status()
        with self.db.session() as session:
            row = EvolutionCycle(
                id="preview_" + uuid4().hex[:24],
                status="queued",
                payload_json={
                    "preview": True,
                    "revision": state["revision"],
                    "config": state["config"],
                },
            )
            session.add(row)
            session.flush()
            view = cycle_view(row)
        invalidate_evolution_caches(self.db, cycle_id=row.id)
        return view

    def _save_cycle(self, cycle_id: str, status: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.db.session() as session:
            row = session.get(EvolutionCycle, cycle_id, with_for_update=True)
            assert row is not None
            row.status, row.payload_json = status, payload
            session.flush()
            view = cycle_view(row)
        invalidate_evolution_caches(self.db, cycle_id=cycle_id)
        return view

    def tick(self, now: datetime | None = None) -> dict[str, Any]:
        clock_frozen = now is not None
        now = now or datetime.now(UTC)
        with research_lock("evolution-scanner") as owner:
            if owner is None:
                return {"status": "busy"}
            ContinuationLedger(self.db).refresh(now)
            state = self.status()
            config = EvolutionConfig.model_validate(state["config"])
            if config.enabled:
                bucket = int(now.timestamp()) // (config.interval_minutes * 60)
                cycle_id = f"evo_{state['revision']}_{bucket}"
                with self.db.session() as session:
                    if session.get(EvolutionCycle, cycle_id) is None:
                        session.add(
                            EvolutionCycle(
                                id=cycle_id,
                                status="queued",
                                payload_json={
                                    "preview": False,
                                    "revision": state["revision"],
                                    "config": state["config"],
                                },
                            )
                        )
                invalidate_evolution_caches(self.db, cycle_id=cycle_id)
            with self.db.session() as session:
                row = session.scalar(
                    select(EvolutionCycle)
                    .where(EvolutionCycle.status.in_(["queued", "scanning"]))
                    .order_by(EvolutionCycle.created_at)
                    .limit(1)
                )
                if row is None:
                    return {"status": "idle" if config.enabled else "disabled"}
                cycle_id, payload = row.id, dict(row.payload_json)
            mission_id = "arc_evo_" + digest(cycle_id)[:16]
            existing = get_controller(mission_id)
            if existing:
                with self.db.session() as session:
                    receipt = session.get(EvolutionCycle, "budget_" + mission_id)
                    if receipt is not None:
                        payload["budget"] = dict(receipt.payload_json)
                        payload["trigger_source"] = receipt.payload_json.get("trigger_source")
                payload["mission_id"] = mission_id
                return self._save_cycle(cycle_id, "research_created", payload)
            self._save_cycle(cycle_id, "scanning", payload)
            try:
                config = EvolutionConfig.model_validate(payload["config"])
                diagnostics, chosen = self._scan(
                    config,
                    now,
                    on_progress=lambda rows: self._save_cycle(
                        cycle_id, "scanning", {**payload, "diagnostics": list(rows)}
                    ),
                )
                payload["diagnostics"] = diagnostics
                owner()
                latest = self.status()
                seat_demand = relay_seat_demand(diagnostics, latest["budget"], config)
                if seat_demand is not None:
                    payload["relay_seat_demand"] = seat_demand
                if payload["preview"]:
                    return self._save_cycle(cycle_id, "preview_complete", payload)
                ContinuationLedger(self.db).record_check(cycle_id, diagnostics, latest["budget"])
                if not latest["config"]["enabled"] or latest["revision"] != payload["revision"]:
                    return self._save_cycle(cycle_id, "cancelled_by_config", payload)
                if chosen is None:
                    return self._save_cycle(cycle_id, "no_action", payload)
                context = chosen
                client = self._client(config)
                has_write_port = (
                    config.target_id == "bitpro"
                    or hasattr(client, "paper_configure")
                    or hasattr(client, "configure_paper")
                    or hasattr(client, "deploy_strategy")
                )
                if not has_write_port:
                    payload["source_strategy_id"] = context["source_strategy_id"]
                    payload["source_instance_id"] = context["source_instance_id"]
                    payload["target_id"] = config.target_id
                    payload["skip_reason"] = "target_paper_write_port_not_migrated"
                    return self._save_cycle(cycle_id, "deferred_target_write_port", payload)
                from hypertrade.arc.regime import collect_regime

                memory = self._memory(context, now)
                context["market_regime"] = collect_regime(self._client(config), context)
                payload["memory_count"] = len(memory)
                payload["memory_manifest"] = context["memory_manifest"]
                context["memory"] = memory
                context["cycle_id"] = cycle_id
                research_capital = Decimal(
                    str(context.get("research_capital") or config.paper_capital)
                )
                exploration = context["trigger_source"] in (
                    "launch",
                    "proactive",
                ) and not context.get("short_term_emergency")
                provider_name = (
                    RULE_TWEAK_PROVIDER
                    if exploration and config.exploration_provider == "rule_tweak"
                    else config.research_provider
                )
                selected = config.research_direction_policy
                if (selected and config.target_id == "bitpro"
                        and provider_name == RULE_TWEAK_PROVIDER):
                    from hypertrade.arc.rule_tweak import research_direction_order

                    context["research_policy_id"] = selected.id
                    context["research_key_votes"] = selected.key_votes
                    context["research_stable_key_order"] = selected.use_history
                    context["research_direction_order"] = research_direction_order(
                        list(selected.priority), selected.use_history,
                        [r for r in memory if r.get("type") == "forward_outcome"],
                    )
                research_windows = ResearchWindowsV1.model_validate(context["research_windows"])
                timeframe = context["baseline"]["strategy_spec"]["timeframe"]
                goal = ARCGoalV1(
                    objective=(
                        "依据有来源的原Paper观察、历史成交样本和开发实验提出可证伪优化方向；"
                        "触发来源为" + context["trigger_source"] + "，稳定表现不得声称退化；"
                        "保留原策略，通过同窗比较和最终门槛后按配置评审独立Paper。"
                    ),
                    symbols=declared_symbols(context["baseline"]["strategy_spec"]),
                    timeframes=[timeframe],
                    research_mode="avo",
                    provider_name=provider_name,
                    paper_review_required=True,
                    paper_review_mode=config.paper_review_mode,
                    paper_admission=config.paper_admission,
                    paper_initial_equity=research_capital,
                    evolution_context=context,
                    research_windows=research_windows,
                    feedback=PaperFeedbackPolicyV1(enabled=True, threshold_pp=config.threshold_pp),
                    budget=ARCBudgetV1(
                        max_candidates=config.max_candidates,
                        max_model_calls=config.max_model_calls,
                        max_backtests=config.max_backtests,
                    ),
                    success_criteria=effective_validation_criteria(
                        config.paper_criteria,
                        validation_days=research_windows.validation_days,
                        timeframe=timeframe,
                    ),
                )
                ctrl = ARCController(mission_id=mission_id, goal=goal)
                ctrl.projection.created_by = "paper-evolution-worker"
                owner()
                # Config and source identity are rechecked immediately before creating new work.
                current = self.status()
                if current["revision"] != payload["revision"] or not current["config"]["enabled"]:
                    return self._save_cycle(cycle_id, "cancelled_by_config", payload)
                fresh_session = read_ports(self._client(config)).get_session_snapshot(
                    strategy_id=str(context["source_strategy_id"]),
                    instance_id=context["source_instance_id"],
                )
                fresh = {
                    "instance_id": fresh_session.instance_id,
                    "strategy_version": fresh_session.strategy_version,
                    "config_version": fresh_session.config_version,
                    "status": fresh_session.status,
                }
                if any(
                    fresh.get(k) != context["source_snapshot"].get(k)
                    for k in ["instance_id", "strategy_version", "config_version", "status"]
                ):
                    payload["skip_reason"] = "原模拟盘身份或版本在诊断期间发生变化"
                    return self._save_cycle(cycle_id, "source_changed", payload)
                source_now = read_ports(self._client(config)).get_strategy_source(
                    str(context["source_strategy_id"])
                )
                if source_now.code_sha256 != context["source_code_sha256"]:
                    return self._save_cycle(cycle_id, "source_changed", payload)
                if (
                    baseline_config({"config": source_now.config}, research_capital)
                    != context["baseline"]["strategy_spec"]["baseline_config"]
                ):
                    return self._save_cycle(cycle_id, "source_changed", payload)
                client_obj = self._client(config)
                if context.get("variant_policy") and hasattr(
                    client_obj, "strategy_research_variant_policy"
                ):
                    try:
                        curr_policy = client_obj.strategy_research_variant_policy(
                            strategy_id=int(context["source_strategy_id"])
                        )
                        expected_identity = context["variant_policy"].get(
                            "parent_execution_identity_sha256"
                        )
                        current_identity = curr_policy.get("parent_execution_identity_sha256")
                        # Manifest drift from an unrelated deploy is not a parent change.
                        # A missing hash must not fall back to that manifest check.
                        if not isinstance(expected_identity, str) or not re.fullmatch(
                            r"[0-9a-f]{64}", expected_identity
                        ):
                            payload["skip_reason"] = "巡检时的父策略执行身份缺失，不能只按清单校验"
                            return self._save_cycle(cycle_id, "source_changed", payload)
                        if not isinstance(current_identity, str) or not re.fullmatch(
                            r"[0-9a-f]{64}", current_identity
                        ):
                            payload["skip_reason"] = "当前父策略执行身份缺失，不能只按清单校验"
                            return self._save_cycle(cycle_id, "source_changed", payload)
                        if current_identity != expected_identity:
                            payload["skip_reason"] = "原策略执行身份在诊断期间发生变化"
                            return self._save_cycle(cycle_id, "source_changed", payload)
                    except Exception as exc:
                        payload["skip_reason"] = "无法再次核验原策略参数政策"
                        payload["skip_error"] = failure_text(exc)
                        payload["skip_error_id"] = record_runtime_error(
                            "evolution.variant_policy_recheck",
                            exc,
                            context={"cycle_id": cycle_id},
                            db=self.db,
                        )["error_id"]
                        return self._save_cycle(cycle_id, "source_changed", payload)
                from hypertrade.arc.research_budget import admit

                payload["budget"] = admit(
                    ctrl,
                    now=now if clock_frozen else datetime.now(UTC),
                    revision=payload["revision"],
                    db=self.db,
                )
                payload["trigger_source"] = context["trigger_source"]
                payload["provider_name"] = provider_name
                if not payload["budget"]["accepted"]:
                    return self._save_cycle(cycle_id, "deferred", payload)
                payload["mission_id"] = mission_id
                payload["source_strategy_id"] = context["source_strategy_id"]
                return self._save_cycle(cycle_id, "research_created", payload)
            except Exception as exc:
                described = record_runtime_error(
                    "evolution.tick", exc, context={"cycle_id": cycle_id}, db=self.db
                )
                payload["error"] = type(exc).__name__
                payload["error_message"] = described["message"][:500]
                payload["error_id"] = described["error_id"]
                return self._save_cycle(cycle_id, "error", payload)

    def _client(self, config: EvolutionConfig | None = None) -> Any:
        target_id = config.target_id if config is not None else active_market_target_id()
        if self.client is None or (
            self._client_target_id is not None and self._client_target_id != target_id
        ):
            self.client = adapter_for_target(target_id)
            self._client_target_id = target_id
        return self.client

    def _scan(
        self,
        config: EvolutionConfig,
        now: datetime,
        on_progress: Callable[[list[dict[str, Any]]], Any] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        client = self._client(config)
        profile = get_market_target(config.target_id).profile
        required = ("running_inventory", "session_snapshot", "return_series", "session_trades")
        missing = [name for name in required if not getattr(profile.capabilities, name)]
        if missing:
            return (
                [
                    {
                        "status": "unavailable",
                        "reason": "target_read_capabilities_missing:" + ",".join(missing),
                    }
                ],
                None,
            )
        ports = read_ports(client)
        rows = ports.list_running_strategies(50)
        total, unavailable = ports.inventory_coverage()
        diagnostics = []
        invalid_inventory_rows = 0
        for row in unavailable:
            try:
                sid = (
                    int(row.strategy_id)
                    if profile.strategy_id_format == "integer"
                    else row.strategy_id
                )
            except (TypeError, ValueError):
                invalid_inventory_rows += 1
                continue
            if (isinstance(sid, int) and sid <= 0) or (isinstance(sid, str) and not sid.strip()):
                invalid_inventory_rows += 1
                continue
            if config.strategy_ids and sid not in config.strategy_ids:
                continue
            diagnostics.append(
                {
                    "target_id": config.target_id,
                    "strategy_id": sid,
                    "status": "unavailable",
                    **upstream_read_unavailable(now),
                }
            )
        if invalid_inventory_rows:
            diagnostics.append(
                {
                    "target_id": config.target_id,
                    "status": "partial_coverage",
                    "reason": "上游运行策略清单存在无效身份的行，本轮无法归属策略；请核对只读清单",
                    "unattributed_count": invalid_inventory_rows,
                }
            )
        if total > 50:
            diagnostics.append(
                {
                    "status": "partial_coverage",
                    "reason": "本轮最多扫描50个运行策略，未扫描部分不作结论",
                }
            )
        chosen = None
        from hypertrade.arc.research_budget import (
            budget_status,
            source_cooldown_hours,
            source_key,
        )

        budget: dict[str, Any] | None = None

        def rank(context: dict[str, Any]) -> tuple[Any, ...]:
            nonlocal budget
            if budget is None:
                budget = budget_status(self.db, config, now)
            source = budget["sources"].get(
                source_key(
                    context["target_id"],
                    context["source_strategy_id"],
                    context["source_instance_id"],
                ),
                {},
            )
            until = datetime.fromisoformat(
                source.get("cooldown_at", "1970-01-01T00:00:00+00:00")
            ) + timedelta(hours=source_cooldown_hours(source, config, failure_fingerprint(context)))
            blocked = source.get("busy", False) or now < until
            preferred = "degradation"
            # BitPro parents can race several challengers: among equally urgent sources, the one
            # with the most seats still open (free minus candidates already queued) goes first.
            open_seats = (context.get("relay_seats") or {}).get("open", source.get("slots_open", 0))
            return (
                blocked,
                not context.get("short_term_emergency", False),
                context["trigger_source"] != preferred,
                -open_seats,
                source.get("last_admitted_at", ""),
                context["source_strategy_id"],
            )

        end = (
            now
            if profile.calendar.mode == "sessions"
            else now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        )
        for row in sorted(
            rows,
            key=lambda item: (
                int(item.strategy_id)
                if profile.strategy_id_format == "integer"
                else item.strategy_id
            ),
        ):
            sid = (
                int(row.strategy_id) if profile.strategy_id_format == "integer" else row.strategy_id
            )
            if config.strategy_ids and sid not in config.strategy_ids:
                continue
            diagnostic: dict[str, Any] = {
                "target_id": config.target_id,
                "strategy_id": sid,
                "name": row.name,
                "attribution_report": attribution_report({"strategy_id": sid}, now),
            }
            diagnostics.append(diagnostic)
            snapshot: dict[str, Any] = {}
            snapshot_read = False
            try:
                session = ports.get_session_snapshot(strategy_id=str(sid))
                snapshot_read = True
                snapshot = {
                    **(session.source or {}),
                    "strategy_id": session.strategy_id,
                    "instance_id": session.instance_id,
                    "strategy_version": session.strategy_version,
                    "config_version": session.config_version,
                    "status": session.status,
                    "trade_count": session.trade_count,
                    "strategy": {
                        **((session.source or {}).get("strategy") or {}),
                        "symbols": list(session.symbols),
                    },
                    "session": {
                        "started_at": session.session_started_at.isoformat()
                        if session.session_started_at
                        else None
                    },
                }
                if (
                    row.mode != "paper"
                    or snapshot.get("status") != "running"
                    or str(snapshot.get("strategy_id")) != str(sid)
                ):
                    raise ValueError("模拟盘身份或运行状态不满足诊断条件")
                if profile.transport == "bitpro_mcp_v1":
                    diagnostic["attribution_report"] = collect_attribution(client, snapshot, now)
                short = {}
                if config.emergency_enabled and profile.transport == "bitpro_mcp_v1":
                    short = collect_short_horizon(
                        ports,
                        snapshot,
                        now,
                        days=config.emergency_days,
                        min_trades=config.emergency_min_trades,
                        threshold_pp=float(config.emergency_drawdown_pp),
                    )
                    diagnostic["short_horizon"] = short
                emergency = verify_short_trigger(short)
                if emergency:
                    feedback = short
                else:
                    try:
                        trade_count = int(snapshot.get("trade_count") or 0)
                        timeframe = str(row.timeframe or snapshot.get("timeframe") or "1D").upper()
                        # 自适应不同 K 线周期的成交门槛 (低频日线/周线策略成交频率较低)
                        effective_min_trades = config.min_trades
                        if timeframe in ("1D", "1W", "1MONTH") and config.min_trades > 10:
                            effective_min_trades = max(5, config.min_trades // 3)

                        if trade_count < effective_min_trades:
                            raise ValueError("成交样本不足")
                        benchmark_symbols = (
                            target_symbols(snapshot, bitpro=profile.transport == "bitpro_mcp_v1")
                            or None
                        )
                        try:
                            feedback = collect_windows(
                                ports,
                                str(snapshot["instance_id"]),
                                str(sid),
                                end,
                                PaperFeedbackPolicyV1(
                                    enabled=True,
                                    threshold_pp=config.threshold_pp,
                                    benchmark_relative=(
                                        config.degradation_basis == "benchmark_relative"
                                    ),
                                ),
                                benchmark_symbols=benchmark_symbols,
                                timeframe=row.timeframe or None,
                                calendar=profile.calendar,
                            )
                        except Exception:
                            if (
                                not config.observed_gap_fallback_enabled
                                or profile.transport != "bitpro_mcp_v1"
                            ):
                                raise
                            observed = collect_observed_long_window(
                                ports,
                                snapshot,
                                end,
                                min_trades=effective_min_trades,
                                threshold_pp=float(config.threshold_pp),
                            )
                            if observed.get("status") != "observed":
                                raise
                            feedback = observed
                            diagnostic["long_horizon"] = observed
                    except Exception as exc:
                        if profile.transport != "bitpro_mcp_v1":
                            raise
                        launch: Any = launch_observation(config, snapshot, now)
                        if launch is None:
                            raise
                        feedback = launch
                        diagnostic["launch_evidence_gap"] = failure_text(exc)
                diagnostic["window_receipt_hash"] = digest(
                    {
                        "baseline": feedback.get("baseline_receipt"),
                        "calendar_source_hash": (feedback.get("calendar") or {}).get("source_hash"),
                        "receipts": feedback.get("receipts", []),
                    }
                    if profile.calendar.mode == "sessions"
                    else feedback.get("receipts", [])
                )
                diagnostic.update(
                    status="stable",
                    window=(
                        feedback
                        if emergency
                        or feedback.get("measurement") == LONG_MEASUREMENT
                        or profile.calendar.mode == "sessions"
                        else {k: v for k, v in feedback.items() if k != "receipts"}
                    ),
                )
                launch = feedback.get("measurement") == LAUNCH_MEASUREMENT
                launch_from_stable = False
                if (
                    not feedback["triggered"]
                    and not launch
                    and not config.proactive_enabled
                    and profile.transport == "bitpro_mcp_v1"
                ):
                    stable_launch = launch_observation(config, snapshot, now)
                    if stable_launch is not None:
                        launch = True
                        launch_from_stable = True
                if not feedback["triggered"] and not launch and not config.proactive_enabled:
                    continue
                trigger = (
                    "degradation" if feedback["triggered"] else "launch" if launch else "proactive"
                )
                diagnostic.update(status="opportunity", trigger_source=trigger)
                symbols = target_symbols(snapshot, bitpro=profile.transport == "bitpro_mcp_v1")
                if not symbols:
                    raise ValueError("策略标的为空，无法建立同窗比较基线")
                source_record = ports.get_strategy_source(str(sid))
                source = {"config": source_record.config}
                code = source_record.code
                if not isinstance(code, str) or not code.strip():
                    raise ValueError("无法读取原策略源码，不能建立可复现的比较基线")
                orders = ports.list_fills(str(sid), limit=200)
                start = datetime.fromisoformat(
                    snapshot["session"]["started_at"].replace("Z", "+00:00")
                )
                fills = []
                for trade in orders:
                    if trade.strategy_id != str(sid):
                        raise ValueError("成交记录策略身份不一致")
                    stamp = datetime.fromtimestamp(trade.ts_ms / 1000, UTC)
                    if start <= stamp <= now:
                        fills.append(
                            {
                                "id": trade.fill_id,
                                "timestamp": trade.ts_ms,
                                "symbol": trade.symbol,
                                "side": trade.side,
                                "type": trade.order_type,
                                "price": trade.price,
                                "quantity": trade.qty,
                                "fee": trade.fee,
                                "pnl": trade.pnl,
                            }
                        )
                if not fills and not launch:
                    raise ValueError("当前模拟会话没有可读取的历史成交样本")
                timeframe = str(source_record.timeframe or row.timeframe or "")
                if not timeframe:
                    raise ValueError("原策略周期未明确")
                variant_policy = None
                if hasattr(client, "strategy_research_variant_policy"):
                    try:
                        variant_policy = client.strategy_research_variant_policy(
                            strategy_id=int(sid)
                        )
                    except Exception as exc:
                        text = failure_text(exc)
                        diagnostic["variant_policy_error"] = text
                        diagnostic["variant_policy_error_id"] = record_runtime_error(
                            "evolution.variant_policy_read",
                            exc,
                            context={"strategy_id": str(sid)},
                            db=self.db,
                        )["error_id"]
                        # A missing execution identity is not a transient read failure.
                        # Continuing would create a template or a manifest-only variant.
                        if "parent execution identity" in text:
                            raise
                        variant_policy = None
                # BitPro owns the relay lifecycle. A racing challenger or a challenged,
                # draining or retired parent is mid-relay: its variants could never race
                # (one plan per parent) or would nest a second race, so skip it now and
                # let continuation re-check once the relay ends or is cancelled.
                relay = (variant_policy or {}).get("relay") or {}
                seats = relay_seats(relay)
                if seats is not None:
                    diagnostic["relay_seats"] = seats
                if relay.get("blocks_evolution") is True:
                    diagnostic["relay_hold"] = {
                        key: relay.get(key) for key in ("role", "plan_state", "reason")
                    }
                    diagnostic["skip_reason"] = "relay_in_progress"
                    continue
                if seats is not None and seats["open"] <= 0:
                    # Every free seat is already booked by a reviewed candidate that is about to
                    # start: researching more of them would only pile up behind it.
                    diagnostic["relay_hold"] = {
                        "role": "parent",
                        "plan_state": "queued",
                        "reason": (
                            f"{seats['queued']} 个已审核候选正在排队等位，"
                            f"占满了 {seats['free']} 个空位，入位后再评估"
                        ),
                    }
                    diagnostic["skip_reason"] = "seats_reserved"
                    continue
                # A parent BitPro cannot seal a same-window baseline for fails the same way every
                # time; say so now instead of spending a research slot to find out.
                verdict = baseline_verdict(variant_policy)
                try:
                    blocked = infeasibility(
                        verdict,
                        timeframe=timeframe,
                        windows=research_windows_for_parent(
                            len(symbols),
                            timeframe,
                            as_of=now.astimezone(UTC).date() - timedelta(days=1),
                            variant_policy=variant_policy,
                        ),
                    )
                except ValueError as exc:
                    blocked = {"reason_code": str(exc), "message": "研究窗口放不进回测基准数据上限"}
                if blocked is not None:
                    diagnostic["baseline_infeasible"] = blocked
                    diagnostic["skip_reason"] = "baseline_infeasible"
                    continue
                is_source_variant = False
                parent_execution_identity_sha256 = None
                if variant_policy is not None and variant_policy.get("variant_creation_supported"):
                    is_source_variant = True
                    parent_execution_identity_sha256 = variant_policy.get(
                        "parent_execution_identity_sha256"
                    )
                    if not isinstance(parent_execution_identity_sha256, str) or not re.fullmatch(
                        r"[0-9a-f]{64}", parent_execution_identity_sha256
                    ):
                        raise ValueError("parent execution identity missing")
                if emergency and not is_source_variant:
                    raise ValueError("short_emergency_requires_bound_variant_policy")
                if launch and not is_source_variant:
                    if launch_from_stable:
                        diagnostic["status"] = "stable"
                        diagnostic.pop("trigger_source", None)
                        continue
                    raise ValueError("launch_requires_source_variant_policy")
                if budget is None:
                    budget = budget_status(self.db, config, now)
                source_budget = budget["sources"].get(
                    source_key(config.target_id, sid, str(snapshot["instance_id"])),
                    {},
                )
                active_slot_variants = list(source_budget.get("active_slot_variants") or [])
                # BitPro binds a variant to its parent's capital; any other research
                # capital makes every bound backtest fail its capital receipt.
                research_capital = (
                    source_capital(source["config"]) if is_source_variant else config.paper_capital
                )
                baseline = ARCCandidateAttemptV1(
                    attempt_id="baseline_" + str(sid),
                    candidate_id="baseline_" + str(sid),
                    hypothesis="不可变的原策略比较基线",
                    strategy_code=code,
                    strategy_spec={
                        **({"symbols": symbols} if len(symbols) > 1 else {"symbol": symbols[0]}),
                        "timeframe": timeframe,
                        "baseline_config": baseline_config(source, research_capital),
                        **(
                            {
                                "is_source_variant": True,
                                "parent_strategy_id": variant_policy["parent_strategy_id"],
                                "parent_manifest_sha256": variant_policy["parent_manifest_sha256"],
                                "parent_execution_identity_sha256": (
                                    parent_execution_identity_sha256
                                ),
                            }
                            if is_source_variant and variant_policy
                            else {}
                        ),
                    },
                )
                context = {
                    "target_id": config.target_id,
                    "research_capital": str(research_capital),
                    "trigger_source": trigger,
                    "short_term_emergency": emergency,
                    "source_strategy_id": sid,
                    "source_instance_id": snapshot["instance_id"],
                    "source_snapshot": {
                        k: snapshot.get(k)
                        for k in ["instance_id", "strategy_version", "config_version", "status"]
                    },
                    "source_code_sha256": hashlib.sha256(code.encode()).hexdigest(),
                    "baseline": baseline.model_dump(mode="json"),
                    "paper_feedback": feedback,
                    "attribution_report": diagnostic["attribution_report"],
                    "orders": {
                        "sample_limit": 200,
                        "sample_count": len(fills),
                        "coverage": "recent_session_sample",
                        "fills": fills,
                    },
                    "diagnosis": (
                        (
                            "短期实际净值回撤达到阈值，仅触发受风险约束的研究；"
                            if emergency
                            else "收益下降或回撤扩大达到阈值；"
                            if feedback["triggered"]
                            else (
                                f"母体模拟盘已运行满{config.launch_days}天，"
                                "按空出的变体位主动生成同窗比较候选，不声称退化；"
                            )
                            if launch
                            else "完整观察未达到退化阈值，主动探索可证伪方向；"
                        )
                        + "用成交与研究记忆判断信号、退出和成本方面的改进方向。"
                    ),
                }
                if is_source_variant and variant_policy:
                    context["variant_policy"] = variant_policy
                    if active_slot_variants:
                        context["active_slot_variants"] = active_slot_variants
                    plan = exploration_plan_for_policy(
                        variant_policy,
                        baseline.strategy_spec.get("baseline_config") or {},
                        extra_active_changes=active_slot_variants,
                    )
                    context["exploration_plan"] = plan
                    diagnostic["exploration_plan"] = plan
                if seats is not None:
                    context["relay_seats"] = seats
                diagnostic["order_sample_count"] = len(fills)
                diagnostic["source_code_sha256"] = context["source_code_sha256"]
                diagnostic["variant_creation_supported"] = is_source_variant
                if variant_policy:
                    diagnostic["variant_policy_summary"] = {
                        "supported": is_source_variant,
                        "authorized_parameters_count": len(
                            variant_policy.get("authorized_parameters", [])
                        ),
                        "parent_strategy_id": variant_policy.get("parent_strategy_id"),
                        "parent_manifest_sha256": variant_policy.get("parent_manifest_sha256"),
                        "parent_execution_identity_sha256": variant_policy.get(
                            "parent_execution_identity_sha256"
                        ),
                    }
                if chosen is None or rank(context) < rank(chosen):
                    chosen = context
            except Exception as exc:
                diagnostic.update(status="unavailable", reason=failure_text(exc))
                failure = record_runtime_error(
                    "evolution.read",
                    exc,
                    context={
                        "strategy_id": sid,
                        "target_id": config.target_id,
                        "snapshot_read": snapshot_read,
                    },
                    db=self.db,
                )
                # Readiness describes the next action, not the original cause.
                # Keep both when a generic readiness message replaces `reason`.
                diagnostic.update(error_message=failure["message"], error_id=failure["error_id"])
                # Explain current sampling separately; never fill the missing historical window.
                identified = (
                    snapshot
                    if str(snapshot.get("strategy_id")) == str(sid)
                    and snapshot.get("status") == "running"
                    else {}
                )
                if isinstance(exc, SnapshotContractError):
                    diagnostic.update(snapshot_contract_unverified(now))
                elif not snapshot_read:
                    diagnostic.update(upstream_read_unavailable(now))
                elif profile.transport == "bitpro_mcp_v1":
                    healed_res = None
                    exc_text = failure_text(exc)
                    identity_ok = bool(
                        identified
                        and identified.get("instance_id")
                        and identified.get("strategy_version")
                        and identified.get("config_version")
                        and (identified.get("session") or {}).get("started_at")
                    )
                    policy_error = any(
                        err in exc_text
                        for err in (
                            "parent execution identity",
                            "source capital",
                            "原策略资金",
                            "variant_policy",
                            "short_emergency_requires_bound_variant_policy",
                            "模拟盘身份或运行状态不满足诊断条件",
                        )
                    )
                    is_window_gap_error = any(
                        kw in exc_text.lower()
                        for kw in (
                            "duplicate_or_missing_samples",
                            "paper_session_younger_than_fourteen_days",
                            "incomplete_window_boundaries",
                            "missing_week_boundary",
                            "14天",
                            "缺少两周",
                            "缺口",
                            "kline",
                            "observed_gap",
                        )
                    )
                    if (
                        not config.proactive_enabled
                        and identity_ok
                        and not policy_error
                        and is_window_gap_error
                    ):
                        healed_res = _heal_bitpro_fallback(sid, snapshot, ports)
                    if healed_res is not None:
                        diag_patch, _ = healed_res
                        diagnostic.update(diag_patch)
                        diagnostic.pop("data_readiness", None)
                    else:
                        diagnostic.update(
                            blocked_data_diagnostic(client, identified, now, exc_text)
                        )
            finally:
                bound_snapshot = snapshot if str(snapshot.get("strategy_id")) == str(sid) else {}
                diagnostic["continuation"] = readiness(
                    bound_snapshot,
                    diagnostic,
                    config,
                    now,
                    profile=profile,
                    snapshot_read=snapshot_read,
                )
                if on_progress is not None:
                    on_progress(diagnostics)
        for diagnostic in diagnostics:
            if "continuation" not in diagnostic and diagnostic.get("strategy_id"):
                diagnostic["continuation"] = readiness(
                    {}, diagnostic, config, now, profile=profile, snapshot_read=False
                )
        return diagnostics, chosen

    def _memory(self, context: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
        memory: list[dict[str, Any]] = []
        scope_symbols = set(declared_symbols(context["baseline"]["strategy_spec"]))
        with self.db.session() as session:
            if load_projection is _DEFAULT_LOAD_PROJECTION:
                # Only development receipts become cross-task memory. Project narrow JSON slices
                # and skip missions without `avo.development` directly in SQL so 200-fill order
                # samples, AVO transcripts, and self-test blobs are never deserialized into RAM.
                memory, _ = load_development_memory_records(
                    session,
                    symbols=scope_symbols,
                    record_limit=200,
                )
            else:
                records = session.scalars(
                    select(ArcMission).order_by(ArcMission.updated_at.desc())
                ).yield_per(20)
                for row in records:
                    if len(memory) >= 200:
                        break
                    projection = load_projection(session, row, with_events=False)
                    goal = projection.goal
                    if goal is None:
                        continue
                    if not scope_symbols.intersection(goal.symbols) or len(memory) >= 200:
                        continue
                    for attempt in projection.attempts:
                        receipt = projection.avo.get("development", {}).get(attempt.attempt_id)
                        if receipt and len(memory) < 200:
                            memory.append(
                                {
                                    "mission_id": row.mission_id,
                                    "candidate_id": attempt.candidate_id,
                                    "hypothesis": attempt.hypothesis,
                                    "spec": attempt.strategy_spec,
                                    "code_sha256": hashlib.sha256(
                                        attempt.strategy_code.encode()
                                    ).hexdigest(),
                                    "capital": str(goal.paper_initial_equity),
                                    "development": receipt,
                                }
                            )
        windows = research_windows_for_parent(
            len(scope_symbols),
            context["baseline"]["strategy_spec"]["timeframe"],
            as_of=now.astimezone(UTC).date() - timedelta(days=1),
            variant_policy=context.get("variant_policy"),
        )
        memory, manifest = MemoryService(self.db).project_research(
            memory,
            symbol=sorted(scope_symbols)[0] if scope_symbols else "",
            symbols=scope_symbols or None,
            timeframe=context["baseline"]["strategy_spec"]["timeframe"],
            windows=windows,
        )
        context["memory_manifest"] = manifest
        context["research_windows"] = windows.model_dump(mode="json")

        def forward_outcome_memory(row: dict[str, Any]) -> dict[str, Any]:
            # One race is evidence about a direction, never a causal conclusion; the
            # prompt tells the model to treat these as noisy and cite them by memory_id.
            return {
                "memory_id": f"outcome:{row['id']}",
                "type": "forward_outcome",
                "evidence_status": "forward_paper_outcome",
                "outcome_id": row["id"],
                "verdict": row["verdict"],
                "relation": row["relation"],
                "generations_back": row["generations_back"],
                "parent_strategy_id": row["parent_strategy_id"],
                "challenger_strategy_id": row["challenger_strategy_id"],
                "mission_id": row["mission_id"],
                "candidate_id": row["candidate_id"],
                "changes": row["changes"],
                "metrics": {
                    key: row["metrics"].get(key)
                    for key in (
                        "excess_return_pct",
                        "parent_net_return_pct",
                        "challenger_net_return_pct",
                        "parent_max_drawdown_pct",
                        "challenger_max_drawdown_pct",
                        "positive_days",
                        "paired_non_tie_days",
                        "observed_hours",
                        "cancellation_reason",
                    )
                },
                "ended_at": row["ended_at"],
                "rule": (
                    "One forward Paper race; changes are relative to that race's parent. "
                    "A noisy observation, not a causal conclusion."
                ),
            }

        # Forward results live under the champion-to-champion chain, so they are only
        # visible after linking and only from the lineage walk. Prepend them: the model
        # sees the first entries of memory, and the newest races are the most relevant.
        outcomes: list[dict[str, Any]] = []
        try:
            ledger = ForwardOutcomeLedger(self.db)
            ledger.link_pending(limit=10)
            rows = ledger.evidence_for_lineage(
                target_id=context["target_id"],
                strategy_id=context["source_strategy_id"],
                ancestors=3,
                limit=8,
            )
        except Exception as exc:  # Research continues on development evidence alone.
            record_runtime_error(
                "evolution.forward_outcomes",
                exc,
                context={
                    "source_strategy_id": str(context["source_strategy_id"]),
                    "target_id": context["target_id"],
                },
                db=self.db,
            )
            manifest["forward_outcomes"] = {
                "policy": "forward_outcome_v1",
                "selected": 0,
                "error": failure_text(exc)[:200],
            }
        else:
            outcomes = [forward_outcome_memory(row) for row in rows]
            manifest["forward_outcomes"] = {
                "policy": "forward_outcome_v1",
                "selected": len(outcomes),
                "won": sum(1 for row in rows if row["verdict"] == "won"),
                "lost": sum(1 for row in rows if row["verdict"] in ("lost_futility", "lost_exam")),
            }

        # Ablations of the losers shown above share the slots ahead of development memory:
        # outcomes and ablations together stay within 8 entries, so at least 12 development
        # entries remain inside the model's 20-entry view.
        ablations: list[dict[str, Any]] = []
        loser_ids = [
            entry["outcome_id"]
            for entry in outcomes
            if entry["verdict"] in ("lost_futility", "lost_exam")
        ]
        try:
            from hypertrade.arc.ablation import ablation_memory

            ablations, manifest["ablations"] = ablation_memory(
                self.db,
                target_id=context["target_id"],
                outcome_ids=loser_ids,
                development_end=windows.window("development")[1],
                limit=max(0, min(4, 8 - len(outcomes))),
            )
        except Exception as exc:  # Research continues without ablation context.
            record_runtime_error(
                "evolution.ablation_memory",
                exc,
                context={
                    "source_strategy_id": str(context["source_strategy_id"]),
                    "target_id": context["target_id"],
                },
                db=self.db,
            )
            manifest["ablations"] = {
                "policy": "ablation_memory_v1",
                "selected": 0,
                "error": failure_text(exc)[:200],
            }
        return [*outcomes, *ablations, *memory]
