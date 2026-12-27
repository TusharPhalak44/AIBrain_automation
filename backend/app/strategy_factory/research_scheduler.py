"""AI Strategy Lab — Autonomous Research Scheduler (Built on Phase 4 Factory & Phase 6 Learning).

Coordinates the continuous research loop:
  1. Picks the next (symbol, setup_type, timeframe) from pair x setup coverage gaps + validated expectancy.
  2. Enforces the configurable daily trial budget (default 50 trials / UTC day).
  3. Invokes `StrategyGenerator` (context = leaderboard + failed runs + operator rules + coverage heatmap).
  4. Filters matching proposals against operator `DONT` rules BEFORE testing (0 trials consumed).
  5. Deduplicates near-identical specs BEFORE testing (0 trials consumed).
  6. Executes every surviving proposal strictly through Phase 4 `StrategyFactory`:
     - Real 3y UTC bars via Phase 2 ParquetBarStore / ohlcv_cache + DataQualityReport gate
     - Walk-forward anchored folds + physical 20% `HoldoutVault` lock (1 evaluation ever)
     - Phase 2 ToD spread, commission, swap + stress test (1.5x spread, 2.0x slippage)
     - Deflated Sharpe + Benjamini-Hochberg FDR counting toward the GLOBAL cumulative trial total
  7. HARD SAFETY INVARIANT: Maximum status produced by the AI research loop is `BACKTEST_PASSED`.
     No AI path can ever create a `SHADOW`, `DEMO`, `LIVE_SMALL`, or `LIVE` stage.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import math
from typing import Any, Dict, List, Optional, Tuple
import uuid
import pandas as pd
from sqlalchemy import desc, func, or_, update
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.data_layer.bar_store import parquet_bar_store
from backend.app.data_layer.data_quality import generate_data_quality_report
from backend.app.db.models import (
    AIInventedSetup,
    AIResearchConfig,
    AIStrategyProposal,
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryRun,
    OperatorRule,
    SystemHealthEvent,
)
from backend.app.db.session import SessionLocal
from backend.app.strategy_factory.data_vault import HoldoutVault
from backend.app.strategy_factory.factory import (
    FACTORY_MAX_STATUS,
    FORBIDDEN_FACTORY_STATUSES,
    FactoryValidationConfig,
    StrategyFactory,
)
from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES
from backend.app.strategy_factory.research_memory import (
    is_dsl_hash_tested,
    log_research_result,
)
from backend.app.strategy_factory.strategy_wallet import (
    add_passing_strategy_to_wallet,
    activate_passed_wallet_strategies,
    evaluate_wallet_demo_retirement,
)
from backend.app.strategy_factory import breakout_retest
from backend.app.strategy_factory.search_space import CombinationSpec
from backend.app.strategy_factory.strategy_generator import (
    LLMProposalError,
    SandboxedPythonStrategy,
    StrategyGenerator,
    build_pair_setup_heatmap,
    coerce_proposal_to_combination_spec,
    evaluate_operator_dont_rules,
    hydrate_all_active_invented_setups,
    hydrate_invented_setup_adapter,
    is_setup_compatible_with_symbol,
    strategy_generator,
    validate_ai_python_strategy,
)
from backend.app.strategy_factory.setup_dsl import verify_dsl_no_lookahead
from backend.app.strategy_lab.ohlcv_cache import load_ohlcv_cache

logger = logging.getLogger(__name__)

DEFAULT_RESEARCH_PAIRS = ["GOLD#", "EURUSD#", "GBPUSD#", "USDJPY#", "BTCUSD#"]
DEFAULT_RESEARCH_SETUPS = [
    "session_breakout_v1",
    "ema_pullback_v1",
    "crypto_volatility_squeeze_v1",
]
DEFAULT_RESEARCH_TFS = ["M1", "M5", "M15", "H1", "H4"]
THREE_YEARS_DAYS = 365 * 3
MIN_HISTORY_DAYS = 365 * 2  # Hard 2-year minimum real history data gate
LLM_BACKOFF_BASE_SEC = 60
LLM_BACKOFF_MAX_SEC = 3600
RESEARCH_LOCK_STALE_SEC = 1800  # 30 minutes stale-lock auto-recovery


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def get_dq_blocked_pairs(cfg: AIResearchConfig) -> Dict[str, Dict[str, Any]]:
    """Return map of SYMBOL -> block metadata for pairs that failed weekly DataQualityReport."""
    try:
        raw = json.loads(getattr(cfg, "dq_blocked_pairs_json", None) or "{}")
        if isinstance(raw, dict):
            return {str(k).upper(): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def set_dq_blocked_pair(
    db: Session,
    cfg: AIResearchConfig,
    symbol: str,
    *,
    reason: str,
    issues: Optional[List[str]] = None,
    timeframe: Optional[str] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    now = now_dt or now_utc()
    blocked = get_dq_blocked_pairs(cfg)
    blocked[symbol.strip().upper()] = {
        "blocked_at_utc": now.isoformat(),
        "timeframe": timeframe,
        "reason": str(reason or "DataQualityReport failed")[:300],
        "issues": list(issues or [])[:10],
    }
    cfg.dq_blocked_pairs_json = json.dumps(blocked, sort_keys=True)
    cfg.updated_at_utc = now
    db.commit()
    return blocked


def clear_dq_blocked_pair(
    db: Session,
    cfg: AIResearchConfig,
    symbol: str,
    *,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    now = now_dt or now_utc()
    blocked = get_dq_blocked_pairs(cfg)
    sym_u = symbol.strip().upper()
    if sym_u in blocked:
        blocked.pop(sym_u, None)
        cfg.dq_blocked_pairs_json = json.dumps(blocked, sort_keys=True)
        cfg.updated_at_utc = now
        db.commit()
    return blocked


def acquire_research_lock(
    db: Session,
    *,
    owner_token: Optional[str] = None,
    stale_sec: int = RESEARCH_LOCK_STALE_SEC,
    now_dt: Optional[datetime] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Atomic MySQL DB single-flight lock on `ai_research_config` (stale after 30 min).

    Guarantees two research cycles can never run concurrently across requests or processes.
    Automatically reclaims a crashed/stale lock older than `stale_sec` seconds.
    """
    cfg = get_or_create_research_config(db)
    now = _as_utc(now_dt or now_utc())
    assert now is not None
    stale_cutoff = now - timedelta(seconds=max(60, int(stale_sec)))
    token = owner_token or f"trial_{uuid.uuid4().hex[:16]}"

    # Detect whether an existing lock is stale before atomic update (for clean audit logging)
    prev_owner = getattr(cfg, "active_lock_owner", None)
    prev_acq = _as_utc(getattr(cfg, "active_lock_acquired_at_utc", None))
    reclaimed_stale = bool(prev_owner and (prev_acq is None or prev_acq <= stale_cutoff))

    # MySQL stores naive DATETIME; compare against naive UTC cutoff cleanly
    cutoff_naive = stale_cutoff.replace(tzinfo=None)
    stmt = (
        update(AIResearchConfig)
        .where(
            AIResearchConfig.id == 1,
            or_(
                AIResearchConfig.active_lock_owner.is_(None),
                AIResearchConfig.active_lock_owner == "",
                AIResearchConfig.active_lock_acquired_at_utc.is_(None),
                AIResearchConfig.active_lock_acquired_at_utc <= cutoff_naive,
            ),
        )
        .values(
            active_lock_owner=token,
            active_lock_acquired_at_utc=now,
            updated_at_utc=now,
        )
    )
    res = db.execute(stmt)
    db.commit()
    db.expire(cfg)

    if int(res.rowcount or 0) == 1:
        if reclaimed_stale:
            logger.warning(
                f"AI Research single-flight lock reclaimed from stale owner '{prev_owner}' "
                f"(acquired_at={prev_acq.isoformat() if prev_acq else None}, stale_sec={stale_sec})."
            )
            # Mark any orphaned RUNNING proposals older than stale_sec as FAILED
            orphans = (
                db.query(AIStrategyProposal)
                .filter(
                    AIStrategyProposal.status == "RUNNING",
                    AIStrategyProposal.updated_at_utc <= cutoff_naive,
                )
                .all()
            )
            for op in orphans:
                op.status = "FAILED"
                op.filter_reason = f"STALE_LOCK_RECLAIMED after {stale_sec}s"
                op.updated_at_utc = now
            if orphans:
                db.commit()
        return True, token, {"acquired": True, "owner": token, "reclaimed_stale": reclaimed_stale}

    db.refresh(cfg)
    holder = getattr(cfg, "active_lock_owner", None)
    holder_acq = _as_utc(getattr(cfg, "active_lock_acquired_at_utc", None))
    age_sec = int((now - holder_acq).total_seconds()) if holder_acq else 0
    return False, token, {
        "acquired": False,
        "holder": holder,
        "acquired_at_utc": holder_acq.isoformat() if holder_acq else None,
        "age_sec": max(0, age_sec),
        "stale_timeout_sec": int(stale_sec),
    }


def release_research_lock(db: Session, owner_token: str) -> None:
    """Release the single-flight DB lock only if currently held by `owner_token`."""
    try:
        db.execute(
            update(AIResearchConfig)
            .where(
                AIResearchConfig.id == 1,
                AIResearchConfig.active_lock_owner == owner_token,
            )
            .values(
                active_lock_owner=None,
                active_lock_acquired_at_utc=None,
                updated_at_utc=now_utc(),
            )
        )
        db.commit()
    except Exception as exc:
        logger.warning(f"Failed releasing AI Research lock '{owner_token}': {exc}")


def get_research_lock_status(db: Session, *, stale_sec: int = RESEARCH_LOCK_STALE_SEC) -> Dict[str, Any]:
    cfg = get_or_create_research_config(db)
    now = _as_utc(now_utc())
    assert now is not None
    owner = getattr(cfg, "active_lock_owner", None)
    acq = _as_utc(getattr(cfg, "active_lock_acquired_at_utc", None))
    if not owner:
        return {
            "locked": False,
            "owner": None,
            "acquired_at_utc": None,
            "age_sec": 0,
            "is_stale": False,
            "stale_timeout_sec": int(stale_sec),
        }
    age_sec = max(0, int((now - acq).total_seconds())) if acq else stale_sec + 1
    return {
        "locked": True,
        "owner": owner,
        "acquired_at_utc": acq.isoformat() if acq else None,
        "age_sec": age_sec,
        "is_stale": age_sec >= int(stale_sec),
        "stale_timeout_sec": int(stale_sec),
    }


def get_or_create_research_config(db: Session) -> AIResearchConfig:
    cfg = db.query(AIResearchConfig).filter(AIResearchConfig.id == 1).first()
    if cfg is None:
        cfg = AIResearchConfig(
            id=1,
            is_running=False,
            daily_trial_budget=50,
            auto_test_proposals=True,
            enabled_pairs_json=json.dumps(DEFAULT_RESEARCH_PAIRS),
            enabled_setups_json=json.dumps(DEFAULT_RESEARCH_SETUPS),
            timeframes_json=json.dumps(DEFAULT_RESEARCH_TFS),
            cycle_interval_sec=300,
        )
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
    return cfg


def parse_config_lists(cfg: AIResearchConfig) -> Tuple[List[str], List[str], List[str]]:
    def _load(raw: Optional[str], fallback: List[str]) -> List[str]:
        try:
            arr = json.loads(raw or "[]")
            if isinstance(arr, list) and arr:
                return [str(x).strip() for x in arr if str(x).strip()]
        except Exception:
            pass
        return list(fallback)

    return (
        _load(cfg.enabled_pairs_json, DEFAULT_RESEARCH_PAIRS),
        _load(cfg.enabled_setups_json, DEFAULT_RESEARCH_SETUPS),
        _load(cfg.timeframes_json, DEFAULT_RESEARCH_TFS),
    )


def get_daily_trials_used(db: Session, *, now_dt: Optional[datetime] = None) -> int:
    """Count total AI Strategy Lab trials executed today (UTC)."""
    now = now_dt or now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used = (
        db.query(func.coalesce(func.sum(FactoryRun.n_trials), 0))
        .filter(
            FactoryRun.started_at_utc >= day_start,
            FactoryRun.code_version_git_sha == "ai-strategy-lab",
        )
        .scalar()
        or 0
    )
    return int(used)


def get_daily_research_tokens_used(db: Session, *, now_dt: Optional[datetime] = None) -> int:
    """Count Gemini tokens used today (UTC) strictly by AI Strategy Lab research calls."""
    from backend.app.db.models import GeminiUsageLedger

    now = _as_utc(now_dt or now_utc())
    assert now is not None
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
    used = (
        db.query(func.coalesce(func.sum(GeminiUsageLedger.total_tokens), 0))
        .filter(
            GeminiUsageLedger.created_at_utc >= day_start,
            GeminiUsageLedger.call_purpose.in_(["AI_STRATEGY_GEN", "AI_NEW_SETUP_INVENTION"]),
        )
        .scalar()
        or 0
    )
    return int(used)


def get_global_trials_total(db: Session) -> int:
    """Return global cumulative trials across ALL factory runs."""
    return int(db.query(func.coalesce(func.sum(FactoryRun.n_trials), 0)).scalar() or 0)


def choose_cycle_mode(
    db: Session,
    cfg: AIResearchConfig,
    *,
    explicit_mode: Optional[str] = None,
    now_dt: Optional[datetime] = None,
) -> str:
    """Select 'NEW_SETUP' vs 'TUNE' using configurable `new_setup_budget_pct` (default 30% new / 70% tune).

    Uses exact proportional cadence over today's UTC proposals so e.g. 30% across 10 cycles yields
    exactly 3 NEW_SETUP cycles and 7 TUNE cycles.
    """
    if explicit_mode:
        m = explicit_mode.strip().upper()
        if m in ("NEW_SETUP", "TUNE"):
            return m

    pct = max(0, min(100, int(getattr(cfg, "new_setup_budget_pct", 30) if getattr(cfg, "new_setup_budget_pct", None) is not None else 30)))
    if pct <= 0:
        return "TUNE"
    if pct >= 100:
        return "NEW_SETUP"

    now = _as_utc(now_dt or now_utc())
    assert now is not None
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_props = (
        db.query(AIStrategyProposal)
        .filter(
            AIStrategyProposal.created_at_utc >= day_start,
            AIStrategyProposal.status.in_(["PROPOSED", "APPROVED", "RUNNING", "TESTED"]),
        )
        .all()
    )
    total_today = len(today_props)
    new_today = sum(1 for p in today_props if str(p.created_by or "").upper() == "LLM_NEW_SETUP")
    # Exact target count of new-setup cycles after (total_today + 1) total cycles
    target_new_after = ((total_today + 1) * pct) // 100
    return "NEW_SETUP" if new_today < target_new_after else "TUNE"


def _cell_is_fully_banned_by_dont_rules(
    symbol: str,
    setup_type: str,
    dont_rules: List[OperatorRule],
) -> bool:
    """Return True if an active DONT rule unconditionally forbids this (symbol, setup_type) across all sessions."""
    from backend.app.strategy_factory.strategy_generator import _extract_text_constraints

    nsym = symbol.strip().upper().rstrip("#")
    nsetup = setup_type.strip().upper()
    for r in dont_rules:
        if not r.active or str(r.rule_type).upper() != "DONT":
            continue
        rp = str(r.scope_pair or "ALL").strip().upper().rstrip("#")
        rs = str(r.scope_setup or "ALL").strip().upper()
        rsess = str(r.scope_session or "ALL").strip().upper()
        scope_block_all = False
        has_narrow_matcher = False
        if r.matcher_json:
            try:
                m = json.loads(r.matcher_json) if isinstance(r.matcher_json, str) else dict(r.matcher_json)
                if isinstance(m, dict):
                    if rp == "ALL" and m.get("scope_pair"):
                        rp = str(m["scope_pair"]).strip().upper().rstrip("#")
                    if rs == "ALL" and m.get("scope_setup"):
                        rs = str(m["scope_setup"]).strip().upper()
                    if rsess == "ALL" and m.get("scope_session"):
                        rsess = str(m["scope_session"]).strip().upper()
                    scope_block_all = bool(m.get("scope_block_all") is True)
                    narrow_keys = {"extracted_constraints", "signal_tf", "trail_mode", "htf_filter", "entry_type", "sl_mode", "min_atr_mult", "max_atr_mult", "forbidden_keywords"}
                    has_narrow_matcher = any(bool(m.get(k)) for k in narrow_keys)
            except Exception:
                pass
        if rsess != "ALL":
            continue
        pair_match = (rp == "ALL") or (rp == nsym)
        setup_match = (rs == "ALL") or (rs == nsetup)
        if pair_match and setup_match and (rp != "ALL" or rs != "ALL"):
            # Any active DONT rule scoping this (pair, setup) without narrow parameter constraints
            # bans the cell before calling Gemini (0 tokens spent), even if scope_block_all wasn't explicitly set.
            if not has_narrow_matcher:
                return True
            if scope_block_all:
                return True
            if not r.matcher_json and not _extract_text_constraints(str(r.rule_text or "").lower()):
                return True
    return False


RETEST_REASON_PREFIX = "[BREAKOUT_RETEST"


def _next_retest_style(db: Session, symbol: str, timeframe: str) -> str:
    """Next confirmation style for this market and timeframe, so each combination gets all of them in turn."""
    done = (
        db.query(func.count(AIStrategyProposal.id))
        .filter(
            func.upper(AIStrategyProposal.symbol) == symbol.upper(),
            func.upper(AIStrategyProposal.timeframe) == timeframe.upper(),
            AIStrategyProposal.selection_reason.like(f"{RETEST_REASON_PREFIX}%"),
        )
        .scalar()
    )
    return breakout_retest.pick_style(int(done or 0))


def _pick_ready_timeframe(
    symbol: str,
    timeframes: List[str],
    proposal_count: int,
    *,
    readiness_cache: Optional[Dict[Tuple[str, str], bool]] = None,
    check_all_tfs: bool = False,
) -> str:
    """Pick timeframe round-robin, skipping unready timeframes (always excluding unready D1, and all unready TFs when check_all_tfs=True)."""
    tfs = [str(t).strip().upper() for t in (timeframes or ["M15", "H1"]) if str(t).strip()]
    if not tfs:
        return "M15"
    sym_u = symbol.strip().upper()

    def _is_ready(tf_name: str) -> bool:
        key = (sym_u, tf_name)
        if readiness_cache is not None and key in readiness_cache:
            return readiness_cache[key]
        try:
            ok, _, _, _, _ = check_real_data_readiness(sym_u, tf_name)
        except Exception:
            ok = False
        if readiness_cache is not None:
            readiness_cache[key] = bool(ok)
        return bool(ok)

    if check_all_tfs:
        ready_tfs = [t for t in tfs if _is_ready(t)]
        if ready_tfs:
            return ready_tfs[int(proposal_count) % len(ready_tfs)]
        return tfs[int(proposal_count) % len(tfs)]

    if "D1" in tfs and len(tfs) > 1:
        if not _is_ready("D1"):
            tfs = [t for t in tfs if t != "D1"]
    return tfs[int(proposal_count) % len(tfs)] if tfs else "M15"


def select_next_research_target(
    db: Session,
    *,
    pairs: List[str],
    setups: List[str],
    timeframes: List[str],
    allow_cross_asset: bool = False,
    dq_blocked_pairs: Optional[Dict[str, Any]] = None,
    check_data_readiness: bool = False,
    cycle_mode: Optional[str] = None,
    retest_focus: bool = False,
) -> Tuple[str, str, str, str, Optional[AIStrategyProposal]]:
    """Choose the next (symbol, setup_type, timeframe) from coverage gaps + validated expectancy."""
    heatmap = build_pair_setup_heatmap(db, pairs=pairs, setups=setups, allow_cross_asset=allow_cross_asset)
    dont_rules = (
        db.query(OperatorRule)
        .filter(OperatorRule.active == True, OperatorRule.rule_type == "DONT")  # noqa: E712
        .all()
    )
    blocked_syms = {str(k).upper() for k in (dq_blocked_pairs or {}).keys()}

    # Hard asset-class compatibility + DQ-blocked pair filter
    eligible_cells = [
        c
        for c in heatmap
        if (not c.get("asset_mismatch", False))
        and (str(c["symbol"]).upper() not in blocked_syms)
        and (not _cell_is_fully_banned_by_dont_rules(c["symbol"], c["setup_type"], dont_rules))
    ]
    if not eligible_cells:
        eligible_cells = [
            c
            for c in heatmap
            if (not c.get("asset_mismatch", False)) and (str(c["symbol"]).upper() not in blocked_syms)
        ]
    if not eligible_cells:
        eligible_cells = [c for c in heatmap if not c.get("asset_mismatch", False)]
    if not eligible_cells:
        eligible_cells = heatmap

    # Pre-check real data readiness across configured (symbol, tf) pairs so we skip unready cells BEFORE calling the LLM
    readiness_cache: Dict[Tuple[str, str], bool] = {}
    tfs_norm = [str(t).strip().upper() for t in (timeframes or ["M15", "H1"]) if str(t).strip()]
    if check_data_readiness and eligible_cells and tfs_norm:
        unique_syms = sorted({str(c["symbol"]).upper() for c in eligible_cells})
        sym_has_ready: Dict[str, bool] = {}
        for sym_u in unique_syms:
            has_any = False
            for tf_u in tfs_norm:
                try:
                    ok, _, _, _, _ = check_real_data_readiness(sym_u, tf_u)
                except Exception:
                    ok = False
                readiness_cache[(sym_u, tf_u)] = bool(ok)
                if ok:
                    has_any = True
            sym_has_ready[sym_u] = has_any
        ready_cells = [c for c in eligible_cells if sym_has_ready.get(str(c["symbol"]).upper(), False)]
        if ready_cells:
            eligible_cells = ready_cells

    # Deprioritize cells that already logged INSUFFICIENT_HISTORY today (UTC) so scheduler rotates past them
    today_start = now_utc().replace(hour=0, minute=0, second=0, microsecond=0)
    insuff_today = {
        (str(p.symbol).upper(), str(p.setup_type).lower())
        for p in db.query(AIStrategyProposal)
        .filter(
            AIStrategyProposal.status == "INSUFFICIENT_HISTORY",
            AIStrategyProposal.created_at_utc >= today_start,
        )
        .all()
    }
    non_insuff = [
        c for c in eligible_cells if (str(c["symbol"]).upper(), str(c["setup_type"]).lower()) not in insuff_today
    ]
    if non_insuff:
        eligible_cells = non_insuff

    if not eligible_cells:
        sym = pairs[0] if pairs else "GOLD#"
        setup = setups[0] if setups else "session_breakout_v1"
        tf = timeframes[0] if timeframes else "M15"
        return sym, setup, tf, f"Default target {sym} x {setup} ({tf}).", None

    # 0. NEW_SETUP: invented setups are stored as ai_dsl_* and never fill the family cells below, so the coverage
    # gap would pick the alphabetically first pair forever. Rotate pairs by fewest invented setups instead.
    if str(cycle_mode or "").upper() == "NEW_SETUP":
        syms = sorted({str(c["symbol"]).upper(): c["symbol"] for c in eligible_cells}.items())
        rotation = [AIStrategyProposal.created_by == "LLM_NEW_SETUP"]
        if retest_focus:  # older, unrelated setups must not push a market to the back of the queue
            rotation.append(AIStrategyProposal.selection_reason.like(f"{RETEST_REASON_PREFIX}%"))
        counts = dict(
            db.query(func.upper(AIStrategyProposal.symbol), func.count(AIStrategyProposal.id))
            .filter(*rotation)
            .group_by(func.upper(AIStrategyProposal.symbol))
            .all()
        )
        sym_u, sym = min(syms, key=lambda kv: (int(counts.get(kv[0], 0)), kv[0]))
        n_prev = int(counts.get(sym_u, 0))
        cell = next(c for c in eligible_cells if str(c["symbol"]).upper() == sym_u)
        tf = _pick_ready_timeframe(
            sym,
            timeframes,
            n_prev,
            readiness_cache=readiness_cache if check_data_readiness else None,
            check_all_tfs=check_data_readiness,
        )
        reason = (
            f"New-setup rotation: {sym} has the fewest AI-invented setups ({n_prev}) of "
            f"{len(syms)} eligible pair(s). Testing {tf}."
        )
        return sym, cell["setup_type"], tf, reason, None

    # 1. Coverage gap first: pick cells with zero trials (and fewest proposals)
    untested = [c for c in eligible_cells if int(c["trials"]) == 0]
    if untested:
        untested.sort(key=lambda c: (int(c["proposals"]), c["symbol"], c["setup_type"]))
        pick = untested[0]
        tf = _pick_ready_timeframe(
            pick["symbol"],
            timeframes,
            int(pick["proposals"]),
            readiness_cache=readiness_cache if check_data_readiness else None,
            check_all_tfs=check_data_readiness,
        )
        reason = (
            f"Coverage gap priority: {pick['symbol']} × {pick['setup_type']} has 0 factory trials "
            f"({len(untested)}/{len(eligible_cells)} pair×setup cells still uncovered). Testing {tf} first."
        )
        return pick["symbol"], pick["setup_type"], tf, reason, None

    # 2. Explore/exploit UCB1 score over coverage + best validated expectancy
    total_trials = max(1, sum(int(c["trials"]) for c in eligible_cells))
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for c in eligible_cells:
        n_c = max(1, int(c["trials"]))
        exploit = float(c["best_expectancy_r"]) if c["best_expectancy_r"] is not None else 0.0
        explore = 0.35 * math.sqrt(math.log(total_trials + 1.0) / n_c)
        scored.append((exploit + explore, c))
    scored.sort(key=lambda pair_sc: pair_sc[0], reverse=True)
    best_ucb, pick = scored[0]

    # Pick timeframe round-robin by proposal count for this cell (excluding unready TFs)
    tf = _pick_ready_timeframe(
        pick["symbol"],
        timeframes,
        int(pick["proposals"]),
        readiness_cache=readiness_cache if check_data_readiness else None,
        check_all_tfs=check_data_readiness,
    )

    # Find best prior tested proposal in this cell to use as lineage parent_id
    parent_prop = (
        db.query(AIStrategyProposal)
        .filter(
            AIStrategyProposal.symbol == pick["symbol"],
            AIStrategyProposal.setup_type == pick["setup_type"],
            AIStrategyProposal.status == "TESTED",
        )
        .order_by(desc(AIStrategyProposal.id))
        .first()
    )

    exp_str = (
        f"{pick['best_expectancy_r']:+.3f}R ({pick['best_trades']} trades)"
        if pick["best_expectancy_r"] is not None
        else "no >=100-trade edge yet"
    )
    reason = (
        f"UCB coverage+expectancy selection (score={best_ucb:.3f}): {pick['symbol']} × {pick['setup_type']} "
        f"({tf}) has {pick['trials']} prior trial(s), best validated={exp_str}."
    )
    if parent_prop is not None:
        reason += f" Iterating from parent proposal #{parent_prop.id}."

    return pick["symbol"], pick["setup_type"], tf, reason, parent_prop


def load_real_3y_bars_for_factory(
    symbol: str,
    timeframe: str,
) -> Tuple[Optional[pd.DataFrame], Dict[str, pd.DataFrame], str]:
    """Load up to 3 years of strictly real broker OHLCV bars from Phase 2 Parquet store / local cache."""
    end_dt = now_utc()
    start_dt = end_dt - timedelta(days=THREE_YEARS_DAYS)
    sym = symbol.upper()
    tf = timeframe.upper()

    df = parquet_bar_store.load_bars(sym, tf, start_utc=start_dt, end_utc=end_dt, as_ohlcv_compat=True)
    source = "parquet_bar_store"
    if df is None or df.empty:
        # Try without suffix or with suffix in local real OHLCV cache
        for cand_sym in (sym, f"{sym.rstrip('#')}#", sym.rstrip("#")):
            cached = load_ohlcv_cache(cand_sym, tf)
            if cached is not None and not cached.empty:
                df = cached.copy()
                source = f"ohlcv_cache:{cand_sym}_{tf}"
                break

    if df is None or df.empty:
        return None, {}, f"NO_REAL_DATA:{sym}_{tf}"

    if "time" not in df.columns and "time_utc" in df.columns:
        df = df.rename(columns={"time_utc": "time"})
    df["time"] = pd.to_datetime(df["time"], utc=True)
    df = df.sort_values("time").drop_duplicates(subset=["time"]).reset_index(drop=True)
    # Trim strictly to trailing 3y window if dataset is longer
    cutoff = df["time"].iloc[-1] - pd.Timedelta(days=THREE_YEARS_DAYS)
    df = df[df["time"] >= cutoff].reset_index(drop=True)

    # Load HTF bars strictly from real stores if available
    htf_dfs: Dict[str, pd.DataFrame] = {}
    for htf in ("H1", "H4"):
        if htf == tf:
            continue
        hdf = parquet_bar_store.load_bars(sym, htf, start_utc=start_dt, end_utc=end_dt, as_ohlcv_compat=True)
        if hdf is None or hdf.empty:
            hdf = load_ohlcv_cache(sym, htf)
        if hdf is not None and not hdf.empty:
            if "time" not in hdf.columns and "time_utc" in hdf.columns:
                hdf = hdf.rename(columns={"time_utc": "time"})
            hdf["time"] = pd.to_datetime(hdf["time"], utc=True)
            htf_dfs[htf] = hdf.sort_values("time").drop_duplicates(subset=["time"]).reset_index(drop=True)

    return df, htf_dfs, source


def check_real_data_readiness(
    symbol: str,
    timeframe: str,
    *,
    min_history_days: Optional[int] = None,
) -> Tuple[bool, Optional[pd.DataFrame], Dict[str, pd.DataFrame], str, str]:
    """Verify real history (>= 60 days for M1/M5, >= 2 years for M15/H1/H4) AND passing Phase 2 DataQualityReport.

    Returns `(ok, df, htf_dfs, data_src, reason)`.
    """
    tf_u = str(timeframe or "M15").strip().upper()
    req_days = int(min_history_days) if min_history_days is not None else (60 if tf_u in ("M1", "M5") else MIN_HISTORY_DAYS)
    df, htf_dfs, data_src = load_real_3y_bars_for_factory(symbol, timeframe)
    if df is None or len(df) < 120:
        return (
            False,
            df,
            htf_dfs,
            data_src,
            (
                f"INSUFFICIENT_HISTORY: Only {0 if df is None else len(df)} real bars available for "
                f"{symbol.upper()} {tf_u} ({data_src}); minimum {req_days} days required."
            ),
        )

    times = pd.to_datetime(df["time"], utc=True)
    span_days = float((times.iloc[-1] - times.iloc[0]).total_seconds() / 86400.0)
    if span_days < float(req_days):
        return (
            False,
            df,
            htf_dfs,
            data_src,
            (
                f"INSUFFICIENT_HISTORY: {symbol.upper()} {tf_u} has only {span_days:.1f} days "
                f"of real history ({len(df)} bars, {times.iloc[0].strftime('%Y-%m-%d')} to "
                f"{times.iloc[-1].strftime('%Y-%m-%d')}); minimum {req_days} days required."
            ),
        )

    dq = generate_data_quality_report(
        df,
        symbol=symbol.upper(),
        timeframe=timeframe.upper(),
        source="AI_RESEARCH_DATA_GATE",
        persist=False,
    )
    if not dq.passed:
        return (
            False,
            df,
            htf_dfs,
            data_src,
            (
                f"INSUFFICIENT_HISTORY: DataQualityReport failed for {symbol.upper()} {timeframe.upper()}: "
                f"{'; '.join(dq.issues or ['quality check failed'])}"
            ),
        )

    return True, df, htf_dfs, data_src, "OK"


def auto_expire_stale_pending_proposals(db: Session) -> List[int]:
    """Auto-expire PENDING review proposals whose status failed or whose combination is REJECTED/INSUFFICIENT_DATA/RETIRED."""
    pending = (
        db.query(AIStrategyProposal)
        .filter(AIStrategyProposal.operator_review_status == "PENDING")
        .all()
    )
    if not pending:
        return []

    combo_ids = sorted({int(p.combination_id) for p in pending if p.combination_id})
    lc_map: Dict[int, str] = {}
    if combo_ids:
        for lc in (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id.in_(combo_ids))
            .order_by(desc(CombinationLifecycle.id))
            .all()
        ):
            if lc.combination_id not in lc_map:
                lc_map[lc.combination_id] = str(lc.status or "").upper()

    stale_prop_statuses = {
        "FAILED",
        "REJECTED",
        "LLM_ERROR",
        "FILTERED_BY_RULE",
        "DEDUPED",
        "INSUFFICIENT_HISTORY",
        "BLOCKED_NO_DATA",
    }
    stale_lc_stages = {"REJECTED", "INSUFFICIENT_DATA", "RETIRED"}

    expired_ids: List[int] = []
    now = now_utc()
    for p in pending:
        p_st = str(p.status or "").upper()
        lc_st = lc_map.get(int(p.combination_id), "") if p.combination_id else ""
        if p_st in stale_prop_statuses or lc_st in stale_lc_stages:
            p.operator_review_status = "AUTO_EXPIRED"
            if not p.operator_review_reason:
                p.operator_review_reason = (
                    f"Auto-expired: combination stage={lc_st}"
                    if lc_st in stale_lc_stages
                    else f"Auto-expired: proposal status={p_st}"
                )
            p.updated_at_utc = now
            expired_ids.append(int(p.id))

    if expired_ids:
        db.commit()
    return expired_ids


DAILY_LLM_ERROR_BUDGET_DEFAULT = 15


def get_daily_llm_error_stats(
    db: Session,
    *,
    now_dt: Optional[datetime] = None,
    daily_error_budget: int = DAILY_LLM_ERROR_BUDGET_DEFAULT,
) -> Dict[str, Any]:
    """Return today's (UTC) LLM_ERROR count, breakdown by error_class, and visible daily error budget."""
    import re as _re

    now = _as_utc(now_dt or now_utc())
    assert now is not None
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    today_rows = (
        db.query(AIStrategyProposal)
        .filter(
            AIStrategyProposal.status == "LLM_ERROR",
            AIStrategyProposal.created_at_utc >= day_start,
        )
        .all()
    )
    total_all = db.query(AIStrategyProposal).filter(AIStrategyProposal.status == "LLM_ERROR").count()

    breakdown: Dict[str, int] = {}
    for r in today_rows:
        reason = str(r.filter_reason or "")
        m = _re.match(r"^\[([A-Z0-9_]+)\]", reason)
        cls_name = m.group(1) if m else "LLM_API_ERROR"
        if cls_name == "LLM_INVALID_JSON" and "LLM_JSON_TRUNCATED" in reason:
            cls_name = "LLM_JSON_TRUNCATED"
        elif cls_name == "LLM_API_ERROR":
            low = reason.lower()
            if "certificate" in low or "ssl" in low:
                cls_name = "LLM_SSL_ERROR"
            elif "429" in low or "resource_exhausted" in low:
                cls_name = "LLM_RATE_LIMIT_429"
            elif "503" in low or "unavailable" in low:
                cls_name = "LLM_SERVICE_503"
        breakdown[cls_name] = breakdown.get(cls_name, 0) + 1

    sorted_bd = dict(sorted(breakdown.items(), key=lambda kv: (-kv[1], kv[0])))
    used = len(today_rows)
    budget = max(1, int(daily_error_budget))
    return {
        "errors_today": used,
        "daily_error_budget": budget,
        "error_budget_remaining": max(0, budget - used),
        "error_budget_exceeded": used >= budget,
        "error_breakdown": sorted_bd,
        "total_errors_all_time": int(total_all),
    }


def mark_blocked_no_data_proposals(db: Session) -> List[int]:
    """Auto-mark any pending/proposed review-queue proposals whose pair/TF fails the 2y/DQ data gate as BLOCKED_NO_DATA."""
    candidates = (
        db.query(AIStrategyProposal)
        .filter(
            AIStrategyProposal.operator_review_status == "PENDING",
            AIStrategyProposal.status.in_(["PROPOSED", "TESTED"]),
        )
        .all()
    )
    marked_ids: List[int] = []
    cache: Dict[Tuple[str, str], Tuple[bool, str]] = {}
    for p in candidates:
        key = (str(p.symbol).upper(), str(p.timeframe).upper())
        if key not in cache:
            ok, _, _, _, reason = check_real_data_readiness(key[0], key[1])
            cache[key] = (ok, reason)
        ok, reason = cache[key]
        if not ok:
            p.status = "BLOCKED_NO_DATA"
            p.operator_review_status = "BLOCKED_NO_DATA"
            p.filter_reason = reason
            p.updated_at_utc = now_utc()
            marked_ids.append(int(p.id))
    if marked_ids:
        db.commit()
    return marked_ids


def _wallet_display_name(db: Session, spec: CombinationSpec) -> str:
    """Readable strategy name: the AI's own name when it invented the setup, else pair + timeframe + setup id."""
    inv = db.query(AIInventedSetup).filter(AIInventedSetup.family_id == spec.strategy_id).first()
    return str(inv.name) if inv is not None and inv.name else f"{spec.symbol} {spec.signal_tf} {spec.strategy_id}"


def execute_proposal_in_factory(
    db: Session,
    proposal: AIStrategyProposal,
    *,
    vault_override: Optional[HoldoutVault] = None,
    factory_config: Optional[FactoryValidationConfig] = None,
) -> Dict[str, Any]:
    """Execute one `AIStrategyProposal` strictly through the Phase 4 StrategyFactory.

    NEVER bypasses:
      - Pre-test operator DONT rules
      - AST/sandbox check for optional custom Python
      - Phase 2 DataQualityReport + 3y real data (unless explicit test `vault_override` is passed)
      - Physical HoldoutVault lock, WF folds, ToD costs, stress test, DSR/BH FDR with global trial count
      - Hard maximum status `BACKTEST_PASSED` (NEVER creates LIVE or LIVE_SMALL!)
    """
    raw_spec = json.loads(proposal.spec_json or "{}")
    if proposal.custom_python_code:
        raw_spec["custom_python_code"] = proposal.custom_python_code

    # Hydrate AI-invented Building-Block DSL strategy before coercing CombinationSpec
    custom_strategies: Dict[str, Any] = {}
    strat_id_hint = str(raw_spec.get("strategy_id") or proposal.strategy_id or "").strip()
    if strat_id_hint.startswith("ai_dsl_"):
        inv_row = db.query(AIInventedSetup).filter(AIInventedSetup.family_id == strat_id_hint).first()
        if inv_row is None:
            proposal.status = "FAILED"
            proposal.filter_reason = f"DSL_FAMILY_NOT_FOUND: {strat_id_hint}"
            proposal.updated_at_utc = now_utc()
            db.commit()
            return {"proposal_id": proposal.id, "status": "FAILED", "reason": proposal.filter_reason, "trials_consumed": 0, "passed": False}
        if str(inv_row.status or "").upper() == "BANNED":
            proposal.status = "FILTERED_BY_RULE"
            proposal.filter_reason = f"BANNED_SETUP_FAMILY: {inv_row.name} ({inv_row.family_id})"
            proposal.updated_at_utc = now_utc()
            db.commit()
            return {"proposal_id": proposal.id, "status": "FILTERED_BY_RULE", "reason": proposal.filter_reason, "trials_consumed": 0, "passed": False}
        dsl_adapter = hydrate_invented_setup_adapter(db, strat_id_hint)
        if dsl_adapter is None:
            proposal.status = "FAILED"
            proposal.filter_reason = f"DSL_INVALID_SCHEMA_OR_AST: {strat_id_hint}"
            proposal.updated_at_utc = now_utc()
            db.commit()
            return {"proposal_id": proposal.id, "status": "FAILED", "reason": proposal.filter_reason, "trials_consumed": 0, "passed": False}
        ok_nl, nl_msg = verify_dsl_no_lookahead(dsl_adapter.spec)
        if not ok_nl:
            proposal.status = "REJECTED"
            proposal.filter_reason = nl_msg
            proposal.updated_at_utc = now_utc()
            db.commit()
            return {"proposal_id": proposal.id, "status": "REJECTED", "reason": nl_msg, "trials_consumed": 0, "passed": False}
        custom_strategies[dsl_adapter.id] = dsl_adapter

    spec, custom_code, _ = coerce_proposal_to_combination_spec(
        raw_spec,
        fallback_symbol=proposal.symbol,
        fallback_setup=proposal.setup_type,
        fallback_tf=proposal.timeframe,
    )

    # Re-check active operator DONT rules right before consuming any trial
    dont_rules = (
        db.query(OperatorRule)
        .filter(OperatorRule.active == True, OperatorRule.rule_type == "DONT")  # noqa: E712
        .all()
    )
    blocked, block_reason, _ = evaluate_operator_dont_rules(spec, dont_rules, custom_python_code=custom_code)
    if blocked:
        proposal.status = "FILTERED_BY_RULE"
        proposal.filter_reason = block_reason
        proposal.updated_at_utc = now_utc()
        db.commit()
        try:
            log_research_result(
                db,
                pair=spec.symbol,
                family=spec.strategy_id,
                tf=spec.signal_tf,
                dsl_hash=proposal.proposal_hash or spec.combo_hash,
                pf=0.0,
                expectancy=0.0,
                max_dd=0.0,
                trades=0,
                verdict="FILTERED_BY_RULE",
                fail_reason=block_reason,
            )
        except Exception as mem_exc:
            logger.debug(f"research_memory log skipped: {mem_exc}")
        return {
            "proposal_id": proposal.id,
            "status": "FILTERED_BY_RULE",
            "reason": block_reason,
            "trials_consumed": 0,
            "passed": False,
        }

    # Skip before factory if (pair, tf, dsl_hash) was already tested in strategy_research_log
    dsl_hash_key = str(proposal.proposal_hash or spec.combo_hash)
    if is_dsl_hash_tested(db, spec.symbol, spec.signal_tf, dsl_hash_key):
        dup_msg = f"DSL_HASH_ALREADY_TESTED: {dsl_hash_key[:12]} already recorded for {spec.symbol} {spec.signal_tf}."
        proposal.status = "DEDUPED"
        proposal.filter_reason = dup_msg
        proposal.updated_at_utc = now_utc()
        db.commit()
        return {
            "proposal_id": proposal.id,
            "status": "DEDUPED",
            "reason": dup_msg,
            "trials_consumed": 0,
            "passed": False,
        }

    # Build optional sandboxed custom strategy wrapper
    if custom_code:
        ok, msg = validate_ai_python_strategy(custom_code)
        if not ok:
            proposal.status = "FAILED"
            proposal.filter_reason = msg
            proposal.updated_at_utc = now_utc()
            db.commit()
            return {"proposal_id": proposal.id, "status": "FAILED", "reason": msg, "trials_consumed": 0, "passed": False}
        custom_strategies[spec.strategy_id] = SandboxedPythonStrategy(spec.strategy_id, custom_code)

    # Load 3y real data & enforce hard 2-year + DataQualityReport gate (unless test injected vault_override)
    vault = vault_override
    if vault is None:
        data_ok, df, htf_dfs, data_src, data_reason = check_real_data_readiness(spec.symbol, spec.signal_tf)
        if not data_ok or df is None:
            proposal.status = "INSUFFICIENT_HISTORY"
            proposal.filter_reason = data_reason
            proposal.updated_at_utc = now_utc()
            db.commit()
            return {
                "proposal_id": proposal.id,
                "status": "INSUFFICIENT_HISTORY",
                "reason": data_reason,
                "trials_consumed": 0,
                "passed": False,
            }

        vault = HoldoutVault.from_dataframe(
            df,
            symbol=spec.symbol,
            timeframe=spec.signal_tf,
            htf_dfs=htf_dfs,
        )

    proposal.status = "RUNNING"
    proposal.updated_at_utc = now_utc()
    db.commit()

    # Auto-repair tp1_r / tp2_r up to the mode's net R:R floor (+ spread buffer) before preflight
    # so strategies are never silently rejected by risk_engine.validate_trade_geometry for R:R mismatch.
    try:
        from backend.app.core.risk_engine import repair_rr_targets

        _custom_strat = custom_strategies.get(spec.strategy_id)
        _eff_mode = (
            str(getattr(getattr(_custom_strat, "spec", None), "mode", "") or "").upper()
            or ("SCALP" if str(spec.signal_tf or "").upper() in ("M1", "M5", "M15", "M30") else "SWING")
        )
        _tp_rule = dict(spec.tp_rule or {})
        _cur_tp1 = float(_tp_rule.get("tp1_r", 1.5))
        _cur_tp2 = float(_tp_rule.get("tp2_r", max(2.5, _cur_tp1 + 1.0)))
        _new_tp1, _new_tp2, _repaired = repair_rr_targets(_cur_tp1, _cur_tp2, _eff_mode)
        if _repaired:
            _tp_rule["tp1_r"] = _new_tp1
            _tp_rule["tp2_r"] = _new_tp2
            spec.tp_rule = _tp_rule
            if _custom_strat is not None and hasattr(_custom_strat, "spec") and hasattr(_custom_strat.spec, "tp_profile"):
                _custom_strat.spec.tp_profile.tp1_r = _new_tp1
                _custom_strat.spec.tp_profile.tp2_r = _new_tp2
            logger.info(
                f"Auto-repaired R:R before preflight for proposal #{proposal.id} ({spec.symbol} {spec.signal_tf} {_eff_mode}): "
                f"tp1_r {_cur_tp1}->{_new_tp1}, tp2_r {_cur_tp2}->{_new_tp2}"
            )
    except Exception as _rr_exc:
        logger.debug(f"R:R auto-repair skipped: {_rr_exc}")

    # Fast 1-month sample preflight on development data (never touches holdout):
    # reject 0-signal DSL/candidates as NO_SIGNALS before running full 3y IS + WF backtest.
    from backend.app.strategy_factory.worker import preflight_1m_signal_check

    try:
        _dev_df, _dev_htf = vault.development.get_dev_df()
        _pf_ok, _pf_reason = preflight_1m_signal_check(
            spec.to_canonical_dict(),
            _dev_df,
            _dev_htf,
            custom_strategy=custom_strategies.get(spec.strategy_id),
            sample_days=90,
        )
    except Exception as _pf_exc:
        logger.debug(f"preflight_1m_signal_check skipped: {_pf_exc}")
        _pf_ok, _pf_reason = True, None

    if not _pf_ok:
        ns_reason = _pf_reason or "NO_SIGNALS: 0 trades on 30d sample"
        proposal.status = "NO_SIGNALS"
        proposal.filter_reason = ns_reason
        proposal.operator_review_status = "AUTO_EXPIRED"
        proposal.operator_review_reason = ns_reason
        proposal.updated_at_utc = now_utc()
        db.commit()
        try:
            log_research_result(
                db,
                pair=spec.symbol,
                family=spec.strategy_id,
                tf=spec.signal_tf,
                dsl_hash=dsl_hash_key,
                pf=0.0,
                expectancy=0.0,
                max_dd=0.0,
                trades=0,
                verdict="NO_SIGNALS",
                fail_reason=ns_reason,
            )
        except Exception as mem_exc:
            logger.debug(f"research_memory NO_SIGNALS log skipped: {mem_exc}")
        return {
            "proposal_id": proposal.id,
            "status": "NO_SIGNALS",
            "reason": ns_reason,
            "trials_consumed": 0,
            "passed": False,
        }

    cfg = factory_config or FactoryValidationConfig(
        optuna_trials_per_top=0,
        optuna_top_k=0,
        max_workers=1,
        count_global_trials=True,
        enable_near_miss_sweep=True,
        near_miss_max_variants=4,
    )
    cfg.count_global_trials = True

    factory = StrategyFactory(config=cfg, custom_strategies=custom_strategies)
    try:
        res = factory.run(
            db,
            vault=vault,
            candidates=[spec],
            strategy_family=f"ai_lab:{spec.strategy_id}",
            code_version_git_sha="ai-strategy-lab",
            use_optuna_refinement=False,
        )
    except Exception as exc:
        proposal.status = "FAILED"
        proposal.operator_review_status = "AUTO_EXPIRED"
        proposal.filter_reason = f"FACTORY_ERROR: {exc}"
        proposal.updated_at_utc = now_utc()
        db.commit()
        return {
            "proposal_id": proposal.id,
            "status": "FAILED",
            "reason": str(exc),
            "trials_consumed": 0,
            "passed": False,
        }

    # Resolve resulting Combination and verify hard safety invariant (NEVER LIVE / LIVE_SMALL!)
    combo = db.query(Combination).filter(Combination.combo_hash == spec.combo_hash).first()
    combo_status = "REJECTED"
    if combo is not None:
        latest_lc = (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id == combo.id)
            .order_by(desc(CombinationLifecycle.id))
            .first()
        )
        if latest_lc is not None:
            combo_status = latest_lc.status.upper()
            if combo_status in FORBIDDEN_FACTORY_STATUSES:
                raise RuntimeError(
                    f"SAFETY VIOLATION: AI Strategy Lab produced forbidden lifecycle stage '{combo_status}'."
                )

    proposal.factory_run_id = int(res["run_id"])
    proposal.combination_id = combo.id if combo else None
    proposal.status = "TESTED"
    if combo_status in ("REJECTED", "INSUFFICIENT_DATA", "RETIRED"):
        proposal.operator_review_status = "AUTO_EXPIRED"
        if not proposal.operator_review_reason:
            proposal.operator_review_reason = f"Auto-expired: factory lifecycle={combo_status}"
    proposal.updated_at_utc = now_utc()
    db.commit()

    passed_ids = res.get("passed_combination_ids") or [
        int(pc["combination_id"]) for pc in (res.get("passed_combinations") or []) if pc.get("combination_id")
    ]
    did_pass = bool(combo and combo.id in passed_ids)

    from backend.app.strategy_factory.strategy_wallet import collect_backtest_details

    # Record every factory verdict into strategy_research_log (research_memory)
    try:
        wf_row = (
            db.query(FactoryBacktestResult)
            .filter(
                FactoryBacktestResult.combination_id == combo.id,
                FactoryBacktestResult.run_id == int(res["run_id"]),
                FactoryBacktestResult.window_type == "WF_OOS",
            )
            .order_by(desc(FactoryBacktestResult.id))
            .first()
            if combo is not None
            else None
        )
        is_row = (
            db.query(FactoryBacktestResult)
            .filter(
                FactoryBacktestResult.combination_id == combo.id,
                FactoryBacktestResult.run_id == int(res["run_id"]),
                FactoryBacktestResult.window_type == "IS",
            )
            .order_by(desc(FactoryBacktestResult.id))
            .first()
            if combo is not None
            else None
        )
        metric_row = wf_row if (wf_row is not None and int(wf_row.trades or 0) > 0) else (is_row or wf_row)
        fail_list = json.loads(wf_row.fail_reasons_json or "[]") if wf_row is not None else []
        from backend.app.strategy_factory.strategy_wallet import (
            add_probation_strategy_to_wallet,
            is_probation_eligible,
        )
        probation_ok = (not did_pass) and (wf_row is not None) and is_probation_eligible(
            wf_pf=float(wf_row.profit_factor or 0.0),
            wf_exp_r=float(wf_row.expectancy_r or 0.0),
            wf_dd_pct=float(wf_row.max_dd_pct or 0.0),
            fail_reasons=fail_list,
        )
        verdict_str = "PASS" if did_pass else ("PROBATION" if probation_ok else "FAIL")
        log_research_result(
            db,
            pair=spec.symbol,
            family=spec.strategy_id,
            tf=spec.signal_tf,
            dsl_hash=dsl_hash_key,
            pf=float(metric_row.profit_factor) if metric_row is not None else 0.0,
            expectancy=float(metric_row.expectancy_r) if metric_row is not None else 0.0,
            max_dd=float(metric_row.max_dd_pct) if metric_row is not None else 0.0,
            trades=int(metric_row.trades) if metric_row is not None else 0,
            verdict=verdict_str,
            fail_reason=(None if did_pass else (", ".join(str(x) for x in fail_list) or combo_status)),
        )
        if did_pass:
            add_passing_strategy_to_wallet(
                db,
                combination_id=combo.id if combo else None,
                proposal_id=proposal.id,
                symbol=spec.symbol,
                timeframe=spec.signal_tf,
                strategy_id=spec.strategy_id,
                dsl_hash=dsl_hash_key,
                name=_wallet_display_name(db, spec),
                spec_json=spec.canonical_json(),
                pf=float(metric_row.profit_factor) if metric_row is not None else 0.0,
                expectancy_r=float(metric_row.expectancy_r) if metric_row is not None else 0.0,
                max_dd_pct=float(metric_row.max_dd_pct) if metric_row is not None else 0.0,
                trades=int(metric_row.trades) if metric_row is not None else 0,
                details=collect_backtest_details(db, combo.id, int(res["run_id"])),
                auto_demo=bool(getattr(get_or_create_research_config(db), "auto_demo_enabled", True)),
            )
        elif probation_ok:
            add_probation_strategy_to_wallet(
                db,
                combination_id=combo.id if combo else None,
                proposal_id=proposal.id,
                symbol=spec.symbol,
                timeframe=spec.signal_tf,
                strategy_id=spec.strategy_id,
                dsl_hash=dsl_hash_key,
                name=_wallet_display_name(db, spec),
                spec_json=spec.canonical_json(),
                pf=float(wf_row.profit_factor or 0.0),
                expectancy_r=float(wf_row.expectancy_r or 0.0),
                max_dd_pct=float(wf_row.max_dd_pct or 0.0),
                trades=int(wf_row.trades or 0),
                details=collect_backtest_details(db, combo.id, int(res["run_id"])),
            )
    except Exception as mem_exc:
        db.rollback()
        logger.warning(f"Saving the verdict or wallet entry failed for proposal #{proposal.id}: {mem_exc}")

    return {
        "proposal_id": proposal.id,
        "status": "TESTED",
        "factory_run_id": int(res["run_id"]),
        "combination_id": combo.id if combo else None,
        "combination_status": combo_status,
        "passed": did_pass,
        "n_trials": int(res.get("n_trials_this_run", res.get("n_trials", 1))),
        "total_trials_cumulative": int(res.get("total_trials_cumulative", 1)),
        "gate_summary": res.get("gate_rejections", res.get("gate_summary", {})),
        "max_allowed_status": FACTORY_MAX_STATUS,
    }


class AIResearchScheduler:
    """Autonomous AI Strategy Lab loop operating strictly within daily budget and factory rails."""

    def __init__(self, generator: Optional[StrategyGenerator] = None) -> None:
        self.generator = generator or strategy_generator
        # The live server sets this: cycles then run in a child process (see cycle_process.py)
        self.use_subprocess = False
        self._cycle_process = None
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="ai-strategy-lab-research-loop")
        logger.info("AI Strategy Lab ResearchScheduler background task initialized.")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._cycle_process is not None:
            self._cycle_process.shutdown(terminate=True)
            self._cycle_process = None

    async def _loop(self) -> None:
        while self._stop_event is not None and not self._stop_event.is_set():
            sleep_sec = 30
            try:
                with SessionLocal() as db:
                    cfg = get_or_create_research_config(db)
                    sleep_sec = max(15, min(3600, int(cfg.cycle_interval_sec or 300)))
                    # Weekly Sunday auto-backfill with DataQualityReport (once per Sunday UTC)
                    now = now_utc()
                    today_str = now.strftime("%Y-%m-%d")
                    if now.weekday() == 6 and getattr(cfg, "last_weekly_backfill_date_utc", None) != today_str:
                        await run_weekly_sunday_backfill(db, force=False, now_dt=now)
                    if cfg.is_running:
                        await self.run_single_cycle_async(db)
                    # Evaluate DEMO wallet 20-trade auto-retirement
                    try:
                        evaluate_wallet_demo_retirement(db)
                    except Exception as w_exc:
                        logger.debug(f"Wallet demo retirement check note: {w_exc}")
                    # Start strategies that passed every test on the DEMO account (never LIVE)
                    try:
                        activate_passed_wallet_strategies(db)
                    except Exception as a_exc:
                        db.rollback()
                        logger.warning(f"DEMO activation of passed strategies failed: {a_exc}")
                    # Once-daily Telegram digest when UTC hour >= configured hour
                    digest_hour = max(0, min(23, int(getattr(cfg, "daily_digest_hour_utc", 21) or 21)))
                    if now.hour >= digest_hour and cfg.last_digest_sent_date_utc != today_str:
                        await send_daily_research_digest(db, force=False, now_dt=now)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(f"AIResearchScheduler cycle error: {exc}")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_sec)
            except asyncio.TimeoutError:
                continue

    async def run_single_cycle_async(
        self,
        db: Session,
        *,
        vault_override: Optional[HoldoutVault] = None,
        factory_config: Optional[FactoryValidationConfig] = None,
        override_raw_spec: Optional[Dict[str, Any]] = None,
        override_dsl_raw: Optional[Dict[str, Any]] = None,
        cycle_mode: Optional[str] = None,
        force_execute: Optional[bool] = None,
    ) -> Dict[str, Any]:
        async with self._lock:
            if self.use_subprocess and vault_override is None and factory_config is None and self.generator is strategy_generator:
                if self._cycle_process is None:
                    from backend.app.strategy_factory.cycle_process import ResearchCycleProcess

                    self._cycle_process = ResearchCycleProcess()
                return await self._cycle_process.run(
                    override_raw_spec=override_raw_spec,
                    override_dsl_raw=override_dsl_raw,
                    cycle_mode=cycle_mode,
                    force_execute=force_execute,
                )
            return await asyncio.to_thread(
                self.run_single_cycle,
                db,
                vault_override=vault_override,
                factory_config=factory_config,
                override_raw_spec=override_raw_spec,
                override_dsl_raw=override_dsl_raw,
                cycle_mode=cycle_mode,
                force_execute=force_execute,
            )

    def run_single_cycle(
        self,
        db: Session,
        *,
        vault_override: Optional[HoldoutVault] = None,
        factory_config: Optional[FactoryValidationConfig] = None,
        override_raw_spec: Optional[Dict[str, Any]] = None,
        override_dsl_raw: Optional[Dict[str, Any]] = None,
        cycle_mode: Optional[str] = None,
        force_execute: Optional[bool] = None,
        lock_stale_sec: int = RESEARCH_LOCK_STALE_SEC,
    ) -> Dict[str, Any]:
        """Run ONE autonomous research cycle with single-flight DB lock (stale after 30 min)."""
        acquired, lock_token, lock_meta = acquire_research_lock(db, stale_sec=lock_stale_sec)
        if not acquired:
            msg = (
                f"LOCKED_IN_PROGRESS: Another AI research trial ({lock_meta.get('holder')}) is already running "
                f"(age={lock_meta.get('age_sec')}s / stale_timeout={lock_meta.get('stale_timeout_sec')}s)."
            )
            logger.info(msg)
            return {
                "status": "LOCKED_IN_PROGRESS",
                "reason": msg,
                "lock": lock_meta,
                "trials_consumed": 0,
                "passed": False,
            }

        try:
            return self._run_single_cycle_locked(
                db,
                vault_override=vault_override,
                factory_config=factory_config,
                override_raw_spec=override_raw_spec,
                override_dsl_raw=override_dsl_raw,
                cycle_mode=cycle_mode,
                force_execute=force_execute,
            )
        finally:
            release_research_lock(db, lock_token)

    def _run_single_cycle_locked(
        self,
        db: Session,
        *,
        vault_override: Optional[HoldoutVault] = None,
        factory_config: Optional[FactoryValidationConfig] = None,
        override_raw_spec: Optional[Dict[str, Any]] = None,
        override_dsl_raw: Optional[Dict[str, Any]] = None,
        cycle_mode: Optional[str] = None,
        force_execute: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Execute one research cycle while holding the single-flight DB lock."""
        cfg = get_or_create_research_config(db)
        pairs, setups, timeframes = parse_config_lists(cfg)
        dq_blocked = get_dq_blocked_pairs(cfg)

        # Hydrate KEPT AI-invented families so 70% tuning cycles can also tune them
        hydrate_all_active_invented_setups(db)
        kept_families = [
            s.family_id
            for s in db.query(AIInventedSetup).filter(AIInventedSetup.status == "KEPT").all()
        ]
        for fid in kept_families:
            if fid not in setups:
                setups.append(fid)

        # Breakout-retest focus: every automatic cycle invents one standalone retest strategy
        focus = breakout_retest.normalize_focus(getattr(cfg, "research_focus", None))
        retest_focus = False
        if (
            focus == breakout_retest.FOCUS_BREAKOUT_RETEST
            and override_raw_spec is None
            and override_dsl_raw is None
        ):
            cycle_mode = "NEW_SETUP"
            retest_focus = True

        # Decide cycle mode: NEW_SETUP (default 30% budget) vs TUNE existing (70% budget)
        eff_mode = (
            "NEW_SETUP"
            if override_dsl_raw is not None
            else (
                "TUNE"
                if override_raw_spec is not None
                else choose_cycle_mode(db, cfg, explicit_mode=cycle_mode)
            )
        )

        daily_used = get_daily_trials_used(db)
        budget = max(1, int(cfg.daily_trial_budget or 50))
        if daily_used >= budget:
            msg = f"DAILY_TRIAL_BUDGET_REACHED: {daily_used}/{budget} AI research trials used today (UTC)."
            cfg.last_cycle_at_utc = now_utc()
            cfg.last_cycle_summary = msg
            db.commit()
            return {
                "status": "BUDGET_EXHAUSTED",
                "message": msg,
                "daily_trials_used": daily_used,
                "daily_trial_budget": budget,
            }

        # Enforce configurable daily Gemini token budget (scoped to Strategy Lab research calls)
        if self.generator.use_llm and override_raw_spec is None and override_dsl_raw is None:
            tok_budget = max(1000, int(getattr(cfg, "daily_token_budget", 100000) or 100000))
            tok_used = get_daily_research_tokens_used(db)
            if tok_used >= tok_budget:
                msg = f"DAILY_TOKEN_BUDGET_REACHED: {tok_used:,}/{tok_budget:,} Gemini tokens used today (UTC)."
                cfg.last_cycle_at_utc = now_utc()
                cfg.last_cycle_summary = msg
                db.commit()
                return {
                    "status": "TOKEN_BUDGET_EXHAUSTED",
                    "message": msg,
                    "daily_tokens_used": tok_used,
                    "daily_token_budget": tok_budget,
                    "daily_trials_used": daily_used,
                    "daily_trial_budget": budget,
                    "trials_consumed": 0,
                    "passed": False,
                }

        allow_cross = bool(getattr(cfg, "allow_cross_asset_setups", False))
        precheck_data = (vault_override is None and override_raw_spec is None and override_dsl_raw is None)
        target_symbol, target_setup, target_tf, selection_reason, parent_prop = select_next_research_target(
            db,
            pairs=pairs,
            setups=setups,
            timeframes=timeframes,
            allow_cross_asset=allow_cross,
            dq_blocked_pairs=dq_blocked,
            check_data_readiness=precheck_data,
            cycle_mode=eff_mode,
            retest_focus=retest_focus,
        )
        if override_raw_spec is not None:
            target_symbol = str(override_raw_spec.get("symbol") or target_symbol).upper()
            target_setup = str(override_raw_spec.get("strategy_id") or override_raw_spec.get("setup_type") or target_setup)
            target_tf = str(override_raw_spec.get("signal_tf") or override_raw_spec.get("timeframe") or target_tf).upper()

        # Hard DQ-blocked pair guard (pair failed weekly DataQualityReport)
        if target_symbol.upper() in dq_blocked and vault_override is None:
            blk = dq_blocked[target_symbol.upper()]
            msg = (
                f"DQ_BLOCKED: Pair '{target_symbol}' is blocked after failing DataQualityReport "
                f"({blk.get('reason') or 'quality check failed'}). Re-run backfill & pass DQ to unblock."
            )
            cfg.last_cycle_at_utc = now_utc()
            cfg.last_cycle_summary = msg
            db.commit()
            return {
                "status": "DQ_BLOCKED",
                "symbol": target_symbol,
                "setup_type": target_setup,
                "timeframe": target_tf,
                "reason": msg,
                "dq_block": blk,
                "trials_consumed": 0,
                "passed": False,
                "daily_trials_used": daily_used,
                "daily_trial_budget": budget,
            }

        # Hard asset-class check on explicit/manual specs too (no crypto_* on metals/FX unless enabled)
        if not is_setup_compatible_with_symbol(target_symbol, target_setup, allow_cross_asset=allow_cross):
            msg = (
                f"ASSET_CLASS_MISMATCH: Setup '{target_setup}' is restricted from '{target_symbol}' "
                "(enable 'Allow Cross-Asset Setups' to override)."
            )
            return {
                "status": "ASSET_MISMATCH",
                "symbol": target_symbol,
                "setup_type": target_setup,
                "timeframe": target_tf,
                "reason": msg,
                "trials_consumed": 0,
                "passed": False,
                "daily_trials_used": daily_used,
                "daily_trial_budget": budget,
            }

        now = now_utc()
        template_only = False
        # 1. Hard LLM exponential backoff check (never retry in a tight loop!)
        if self.generator.use_llm and override_raw_spec is None and cfg.llm_backoff_until_utc is not None:
            bo_dt = cfg.llm_backoff_until_utc
            if bo_dt.tzinfo is None:
                bo_dt = bo_dt.replace(tzinfo=timezone.utc)
            if now < bo_dt and retest_focus:
                template_only = True  # built-in retest strategies keep every market moving while the AI is unreachable
            elif now < bo_dt:
                rem_sec = max(1, int((bo_dt - now).total_seconds()))
                msg = (
                    f"LLM_BACKOFF: Backing off for {rem_sec}s until {bo_dt.isoformat()} "
                    f"(consecutive failures={cfg.llm_consecutive_failures}; last error: {cfg.llm_last_error or 'unknown'})."
                )
                return {
                    "status": "LLM_BACKOFF",
                    "reason": msg,
                    "backoff_until_utc": bo_dt.isoformat(),
                    "backoff_remaining_sec": rem_sec,
                    "llm_consecutive_failures": int(cfg.llm_consecutive_failures or 0),
                    "trials_consumed": 0,
                    "passed": False,
                    "daily_trials_used": daily_used,
                    "daily_trial_budget": budget,
                }

        # 2. Hard Data Gate BEFORE invoking LLM or creating review-queue proposals (when real data is used)
        should_execute = cfg.auto_test_proposals if force_execute is None else bool(force_execute)
        ready_sample_df: Optional[pd.DataFrame] = None
        if vault_override is None and override_raw_spec is None and override_dsl_raw is None:
            data_ok, ready_sample_df, _, _, data_reason = check_real_data_readiness(target_symbol, target_tf)
            if not data_ok:
                insuff_prop = AIStrategyProposal(
                    proposal_hash=f"insuff_{target_symbol}_{target_tf}_{int(now.timestamp())}"[:64],
                    parent_id=parent_prop.id if parent_prop else None,
                    symbol=target_symbol,
                    timeframe=target_tf,
                    setup_type=target_setup,
                    strategy_id=target_setup,
                    spec_json=json.dumps({"symbol": target_symbol, "signal_tf": target_tf, "strategy_id": target_setup}),
                    rationale=f"Skipped {target_symbol} {target_tf} ({target_setup}) due to real-data history/quality gate.",
                    selection_reason=selection_reason,
                    status="INSUFFICIENT_HISTORY",
                    filter_reason=data_reason,
                    operator_review_status="BLOCKED_NO_DATA",
                    created_by="SYSTEM_DATA_GATE",
                    llm_model="DATA_GATE",
                    created_at_utc=now,
                    updated_at_utc=now,
                )
                db.add(insuff_prop)
                cfg.last_cycle_at_utc = now
                cfg.last_cycle_summary = f"INSUFFICIENT_HISTORY: {target_symbol} {target_tf} — 0 trials consumed"
                db.commit()
                db.refresh(insuff_prop)
                return {
                    "status": "INSUFFICIENT_HISTORY",
                    "proposal_id": insuff_prop.id,
                    "symbol": target_symbol,
                    "setup_type": target_setup,
                    "timeframe": target_tf,
                    "selection_reason": selection_reason,
                    "reason": data_reason,
                    "trials_consumed": 0,
                    "passed": False,
                    "daily_trials_used": daily_used,
                    "daily_trial_budget": budget,
                }

        # 3. Generate proposal: NEW_SETUP (Building-Block DSL invention) vs TUNE (existing families)
        invented_setup_obj: Optional[AIInventedSetup] = None
        try:
            if eff_mode == "NEW_SETUP":
                if override_dsl_raw is not None:
                    target_symbol = str(override_dsl_raw.get("symbol") or target_symbol).upper()
                    target_tf = str(override_dsl_raw.get("signal_tf") or target_tf).upper()
                retest_style = _next_retest_style(db, target_symbol, target_tf) if retest_focus else None
                new_reason = f"[NEW_SETUP {getattr(cfg, 'new_setup_budget_pct', 30)}% budget] {selection_reason}"
                if retest_style:
                    new_reason = (
                        f"{RETEST_REASON_PREFIX} · {breakout_retest.CONFIRMATION_STYLES[retest_style]['label']}] {selection_reason}"
                    )
                proposal, invented_setup_obj = self.generator.generate_new_setup_proposal(
                    db,
                    target_symbol=target_symbol,
                    target_tf=target_tf,
                    pairs=pairs,
                    setups=setups,
                    selection_reason=new_reason,
                    override_dsl_raw=override_dsl_raw,
                    sample_df=ready_sample_df,
                    retest_style=retest_style,
                    template_only=template_only,
                )
                target_setup = proposal.setup_type
            else:
                proposal = self.generator.generate_proposal(
                    db,
                    target_symbol=target_symbol,
                    target_setup=target_setup,
                    target_tf=target_tf,
                    pairs=pairs,
                    setups=setups,
                    selection_reason=selection_reason,
                    parent_proposal=parent_prop,
                    override_raw_spec=override_raw_spec,
                )
        except LLMProposalError as llm_err:
            err_class = getattr(llm_err, "error_class", None) or llm_err.code
            failures = int(cfg.llm_consecutive_failures or 0) + 1
            backoff_sec = min(LLM_BACKOFF_MAX_SEC, LLM_BACKOFF_BASE_SEC * (2 ** (failures - 1)))
            backoff_until = now + timedelta(seconds=backoff_sec)
            cfg.llm_consecutive_failures = failures
            cfg.llm_backoff_until_utc = backoff_until
            cfg.llm_last_error = f"[{err_class}] {llm_err.message}"
            cfg.last_cycle_at_utc = now
            cfg.last_cycle_summary = (
                f"LLM_ERROR ({err_class}): backing off {backoff_sec}s (failure #{failures}), 0 trials consumed."
            )
            err_prop = AIStrategyProposal(
                proposal_hash=f"llmerr_{target_symbol}_{target_tf}_{int(now.timestamp())}"[:64],
                parent_id=parent_prop.id if parent_prop else None,
                symbol=target_symbol,
                timeframe=target_tf,
                setup_type=target_setup,
                strategy_id=target_setup,
                spec_json=json.dumps({"symbol": target_symbol, "signal_tf": target_tf, "strategy_id": target_setup}),
                rationale=f"LLM proposal generation failed ({err_class}); backed off for {backoff_sec}s.",
                selection_reason=selection_reason,
                status="LLM_ERROR",
                filter_reason=f"[{err_class}] {llm_err.message} (backoff={backoff_sec}s)",
                operator_review_status="REJECTED",
                created_by="ai_research_loop",
                llm_model=llm_err.model_id,
                created_at_utc=now,
                updated_at_utc=now,
            )
            db.add(err_prop)
            db.add(
                SystemHealthEvent(
                    component="AI_RESEARCH_LAB",
                    severity="WARNING",
                    account_type="DEMO",
                    title=f"AI Strategy Lab {err_class} (backoff {backoff_sec}s)",
                    details_json=json.dumps(
                        {
                            "code": llm_err.code,
                            "error_class": err_class,
                            "model_id": llm_err.model_id,
                            "message": llm_err.message,
                            "consecutive_failures": failures,
                            "backoff_sec": backoff_sec,
                            "backoff_until_utc": backoff_until.isoformat(),
                        }
                    ),
                    event_time_utc=now,
                )
            )
            db.commit()
            db.refresh(err_prop)
            logger.warning(f"AI Strategy Lab LLM failure ({err_class}): {llm_err.message}; backing off {backoff_sec}s")
            if retest_focus:
                # One unreachable AI must not freeze research on one market: the next cycle uses a built-in strategy
                cfg.last_cycle_summary += " Built-in retest strategies are tested until the AI is back."
                db.commit()
            return {
                "status": "LLM_ERROR",
                "code": llm_err.code,
                "error_class": err_class,
                "proposal_id": err_prop.id,
                "symbol": target_symbol,
                "setup_type": target_setup,
                "timeframe": target_tf,
                "reason": llm_err.message,
                "backoff_seconds": backoff_sec,
                "backoff_until_utc": backoff_until.isoformat(),
                "llm_consecutive_failures": failures,
                "trials_consumed": 0,
                "passed": False,
                "daily_trials_used": daily_used,
                "daily_trial_budget": budget,
            }

        # Successful LLM generation resets backoff state
        if not template_only and (cfg.llm_consecutive_failures or cfg.llm_backoff_until_utc is not None):
            cfg.llm_consecutive_failures = 0
            cfg.llm_backoff_until_utc = None
            cfg.llm_last_error = None
            db.commit()

        # If filtered by operator DONT rule, deduplicated, or rejected (invalid DSL/lookahead), ZERO trials consumed!
        if proposal.status in ("FILTERED_BY_RULE", "DEDUPED", "REJECTED"):
            summary = f"Proposal #{proposal.id} ({proposal.symbol} {proposal.setup_type}) -> {proposal.status}: {proposal.filter_reason}"
            cfg.last_cycle_at_utc = now_utc()
            cfg.last_cycle_summary = summary
            db.commit()
            try:
                log_research_result(
                    db,
                    pair=str(proposal.symbol or target_symbol).upper(),
                    family=str(proposal.setup_type or target_setup),
                    tf=str(proposal.timeframe or target_tf).upper(),
                    dsl_hash=str(proposal.proposal_hash or ""),
                    pf=0.0,
                    expectancy=0.0,
                    max_dd=0.0,
                    trades=0,
                    verdict=str(proposal.status),
                    fail_reason=proposal.filter_reason,
                )
            except Exception as mem_exc:
                logger.debug(f"research_memory filtered log skipped: {mem_exc}")
            return {
                "status": proposal.status,
                "cycle_mode": eff_mode,
                "proposal_id": proposal.id,
                "invented_setup_id": invented_setup_obj.id if invented_setup_obj else None,
                "symbol": proposal.symbol,
                "setup_type": proposal.setup_type,
                "timeframe": proposal.timeframe,
                "selection_reason": selection_reason,
                "reason": proposal.filter_reason,
                "trials_consumed": 0,
                "passed": False,
                "daily_trials_used": daily_used,
                "daily_trial_budget": budget,
            }

        if not should_execute:
            summary = f"Proposal #{proposal.id} queued for operator review ({proposal.symbol} {proposal.timeframe} {proposal.setup_type})."
            cfg.last_cycle_at_utc = now_utc()
            cfg.last_cycle_summary = summary
            db.commit()
            return {
                "status": "QUEUED_FOR_REVIEW",
                "cycle_mode": eff_mode,
                "proposal_id": proposal.id,
                "invented_setup_id": invented_setup_obj.id if invented_setup_obj else None,
                "symbol": proposal.symbol,
                "setup_type": proposal.setup_type,
                "timeframe": proposal.timeframe,
                "selection_reason": selection_reason,
                "trials_consumed": 0,
                "passed": False,
                "daily_trials_used": daily_used,
                "daily_trial_budget": budget,
            }

        exec_res = execute_proposal_in_factory(
            db,
            proposal,
            vault_override=vault_override,
            factory_config=factory_config,
        )
        new_used = get_daily_trials_used(db)
        summary = (
            f"[{eff_mode}] Proposal #{proposal.id} ({proposal.symbol} {proposal.timeframe} {proposal.setup_type}) "
            f"-> {exec_res.get('combination_status') or exec_res.get('status')} "
            f"(passed={exec_res.get('passed')}, daily={new_used}/{budget})"
        )
        cfg.last_cycle_at_utc = now_utc()
        cfg.last_cycle_summary = summary
        db.commit()
        return {
            **exec_res,
            "cycle_mode": eff_mode,
            "invented_setup_id": invented_setup_obj.id if invented_setup_obj else None,
            "symbol": proposal.symbol,
            "setup_type": proposal.setup_type,
            "timeframe": proposal.timeframe,
            "selection_reason": selection_reason,
            "daily_trials_used": new_used,
            "daily_trial_budget": budget,
        }


# ==============================================================================
# DAILY TELEGRAM DIGEST (Strictly 1 message per UTC day)
# ==============================================================================

def generate_daily_research_digest(
    db: Session,
    *,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build today's AI Strategy Lab digest: tested, passed, rejected + reasons, pending review queue, LLM cost."""
    import html as _html
    from backend.app.ai_brain.usage_tracker import get_daily_llm_usage

    now = now_dt or now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    date_str = day_start.strftime("%Y-%m-%d")

    cfg = get_or_create_research_config(db)
    budget = max(1, int(cfg.daily_trial_budget or 50))
    daily_used = get_daily_trials_used(db, now_dt=now)
    global_trials = get_global_trials_total(db)
    llm_usage = get_daily_llm_usage(db, now_dt=now)

    today_props = (
        db.query(AIStrategyProposal)
        .filter(AIStrategyProposal.created_at_utc >= day_start)
        .order_by(desc(AIStrategyProposal.id))
        .all()
    )

    combo_ids = sorted({int(p.combination_id) for p in today_props if p.combination_id})
    lc_map: Dict[int, str] = {}
    wf_map: Dict[int, FactoryBacktestResult] = {}
    if combo_ids:
        for lc in (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id.in_(combo_ids))
            .order_by(desc(CombinationLifecycle.id))
            .all()
        ):
            if lc.combination_id not in lc_map:
                lc_map[lc.combination_id] = lc.status.upper()
        for r in (
            db.query(FactoryBacktestResult)
            .filter(
                FactoryBacktestResult.combination_id.in_(combo_ids),
                FactoryBacktestResult.window_type == "WF_OOS",
            )
            .order_by(desc(FactoryBacktestResult.id))
            .all()
        ):
            if r.combination_id not in wf_map:
                wf_map[r.combination_id] = r

    tested_items: List[Dict[str, Any]] = []
    passed_items: List[Dict[str, Any]] = []
    rejected_items: List[Dict[str, Any]] = []

    for p in today_props:
        if p.status == "TESTED":
            lc_st = lc_map.get(p.combination_id, "REJECTED") if p.combination_id else "REJECTED"
            wf = wf_map.get(p.combination_id) if p.combination_id else None
            fail_reasons = json.loads(wf.fail_reasons_json or "[]") if wf else []
            item = {
                "proposal_id": p.id,
                "symbol": p.symbol,
                "timeframe": p.timeframe,
                "setup_type": p.setup_type,
                "lifecycle_stage": lc_st,
                "expectancy_r": float(wf.expectancy_r) if wf else 0.0,
                "trades": int(wf.trades) if wf else 0,
                "reason": "; ".join(fail_reasons) if fail_reasons else lc_st,
            }
            tested_items.append(item)
            if lc_st in ("BACKTEST_PASSED", "VALIDATED", "SHADOW", "DEMO", "LIVE_SMALL", "LIVE"):
                passed_items.append(item)
            else:
                rejected_items.append(item)
        elif p.status in ("FILTERED_BY_RULE", "DEDUPED", "INSUFFICIENT_HISTORY", "LLM_ERROR", "REJECTED", "FAILED"):
            rejected_items.append(
                {
                    "proposal_id": p.id,
                    "symbol": p.symbol,
                    "timeframe": p.timeframe,
                    "setup_type": p.setup_type,
                    "lifecycle_stage": p.status,
                    "reason": p.operator_review_reason or p.filter_reason or p.status,
                }
            )

    pending_review = (
        db.query(AIStrategyProposal)
        .filter(
            AIStrategyProposal.operator_review_status == "PENDING",
            AIStrategyProposal.status.in_(["PROPOSED", "TESTED"]),
        )
        .order_by(desc(AIStrategyProposal.id))
        .limit(15)
        .all()
    )
    pending_list = [
        {
            "proposal_id": p.id,
            "symbol": p.symbol,
            "timeframe": p.timeframe,
            "setup_type": p.setup_type,
            "status": p.status,
            "rationale": (p.rationale or "")[:120],
        }
        for p in pending_review
    ]

    lines = [
        f"🧪 <b>AI STRATEGY LAB — DAILY DIGEST ({_html.escape(date_str)} UTC)</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"• <b>Trials Today:</b> <code>{daily_used}/{budget}</code> (Global total: <code>{global_trials}</code>)",
        f"• <b>Tested:</b> <code>{len(tested_items)}</code> | <b>Passed (BACKTEST_PASSED):</b> <code>{len(passed_items)}</code> | <b>Rejected/Skipped:</b> <code>{len(rejected_items)}</code>",
        f"• <b>LLM Usage Today:</b> <code>{llm_usage['calls']}</code> calls · <code>{llm_usage['total_tokens']:,}</code> tokens · <code>${llm_usage['estimated_cost_usd']:.4f}</code>",
    ]

    if passed_items:
        lines.append("\n✅ <b>Passed Factory Gate (Ready for SHADOW Review):</b>")
        for it in passed_items[:5]:
            lines.append(
                f"  • #{it['proposal_id']} <b>{_html.escape(it['symbol'])} {it['timeframe']}</b> "
                f"{_html.escape(it['setup_type'])} ({it['expectancy_r']:+.3f}R, {it['trades']}t)"
            )

    if rejected_items:
        lines.append("\n⛔ <b>Rejected / Skipped &amp; Why:</b>")
        for it in rejected_items[:8]:
            lines.append(
                f"  • #{it['proposal_id']} {_html.escape(it['symbol'])} {it['timeframe']} "
                f"[<code>{_html.escape(it['lifecycle_stage'])}</code>]: {_html.escape(str(it['reason'])[:90])}"
            )

    lines.append(f"\n📋 <b>Waiting in Review Queue ({len(pending_list)}):</b>")
    if pending_list:
        for p in pending_list[:6]:
            lines.append(
                f"  • #{p['proposal_id']} <b>{_html.escape(p['symbol'])} {p['timeframe']}</b> "
                f"{_html.escape(p['setup_type'])} ({_html.escape(p['status'])})"
            )
    else:
        lines.append("  • None pending.")

    html_message = "\n".join(lines)
    return {
        "date_utc": date_str,
        "daily_trials_used": daily_used,
        "daily_trial_budget": budget,
        "global_trials_total": global_trials,
        "tested_count": len(tested_items),
        "passed_count": len(passed_items),
        "rejected_count": len(rejected_items),
        "pending_review_count": len(pending_list),
        "tested": tested_items,
        "passed": passed_items,
        "rejected": rejected_items,
        "pending_review": pending_list,
        "llm_usage": llm_usage,
        "html_message": html_message,
    }


async def send_daily_research_digest(
    db: Session,
    *,
    force: bool = False,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Send at most ONE AI Strategy Lab Telegram digest per UTC day (unless `force=True`)."""
    from backend.app.ai_brain.telegram_notifier import telegram_notifier

    now = now_dt or now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    date_str = now.strftime("%Y-%m-%d")

    cfg = get_or_create_research_config(db)
    digest = generate_daily_research_digest(db, now_dt=now)

    if not force and cfg.last_digest_sent_date_utc == date_str:
        return {
            "sent": False,
            "skipped_reason": "ALREADY_SENT_TODAY",
            "date_utc": date_str,
            "digest": digest,
        }

    delivered = await telegram_notifier.notify_daily_research_digest(
        digest["html_message"],
        date_utc=date_str,
        force_send=force,
    )
    if delivered:
        cfg.last_digest_sent_date_utc = date_str
        cfg.updated_at_utc = now
        db.commit()

    return {
        "sent": bool(delivered),
        "date_utc": date_str,
        "digest": digest,
    }


# ==============================================================================
# WEEKLY SUNDAY AUTO-BACKFILL + DATA QUALITY PAIR BLOCKING
# ==============================================================================

async def run_weekly_sunday_backfill(
    db: Session,
    *,
    force: bool = False,
    now_dt: Optional[datetime] = None,
    pairs_override: Optional[List[str]] = None,
    timeframes: Tuple[str, ...] = ("M15", "H1", "H4", "D1"),
    years: float = 3.0,
) -> Dict[str, Any]:
    """Run weekly Sunday auto-backfill with DataQualityReport; block any pair whose DQ fails.

    Runs automatically on Sunday UTC (weekday() == 6) once per Sunday unless `force=True`.
    """
    from backend.app.ai_brain.telegram_notifier import telegram_notifier

    now = _as_utc(now_dt or now_utc())
    assert now is not None
    date_str = now.strftime("%Y-%m-%d")
    cfg = get_or_create_research_config(db)

    if not force:
        if now.weekday() != 6:
            return {
                "ran": False,
                "skipped_reason": "NOT_SUNDAY",
                "date_utc": date_str,
                "dq_blocked_pairs": get_dq_blocked_pairs(cfg),
            }
        if getattr(cfg, "last_weekly_backfill_date_utc", None) == date_str:
            return {
                "ran": False,
                "skipped_reason": "ALREADY_RAN_THIS_SUNDAY",
                "date_utc": date_str,
                "dq_blocked_pairs": get_dq_blocked_pairs(cfg),
            }

    pairs_cfg, _, _ = parse_config_lists(cfg)
    target_pairs = [str(p).strip().upper() for p in (pairs_override or pairs_cfg) if str(p).strip()]
    results: Dict[str, Any] = {}
    newly_blocked: List[str] = []
    unblocked: List[str] = []

    for sym in target_pairs:
        try:
            bf = await parquet_bar_store.backfill_from_mt5(
                sym,
                timeframes=list(timeframes),
                years=years,
                db=db,
                record_costs=True,
                run_quality_report=True,
            )
            tf_map = bf.get("timeframes") or {}
            failed_tfs: List[str] = []
            failed_issues: List[str] = []
            for tf_name, tf_info in tf_map.items():
                if tf_info.get("quality_passed") is False:
                    failed_tfs.append(tf_name)
                    qr = tf_info.get("quality_report") or {}
                    issues = qr.get("issues") or ([tf_info.get("error")] if tf_info.get("error") else ["DQ failed"])
                    failed_issues.extend([f"{tf_name}: {iss}" for iss in issues if iss])

            results[sym] = {
                "status": "DQ_FAILED" if failed_tfs else "PASSED",
                "failed_timeframes": failed_tfs,
                "issues": failed_issues,
                "timeframes": {
                    k: {
                        "bars_stored": v.get("bars_stored", 0),
                        "coverage_days": v.get("coverage_days", 0.0),
                        "quality_passed": v.get("quality_passed", False),
                        "actual_earliest_utc": v.get("actual_earliest_utc"),
                    }
                    for k, v in tf_map.items()
                },
            }

            if failed_tfs:
                reason = f"Weekly backfill DataQualityReport failed on {', '.join(failed_tfs)}: {'; '.join(failed_issues[:3])}"
                set_dq_blocked_pair(
                    db,
                    cfg,
                    sym,
                    reason=reason,
                    issues=failed_issues,
                    timeframe=",".join(failed_tfs),
                    now_dt=now,
                )
                newly_blocked.append(sym)
                db.add(
                    SystemHealthEvent(
                        component="WEEKLY_BACKFILL",
                        severity="WARNING",
                        account_type="DEMO",
                        title=f"Weekly Backfill DQ Failed — Blocked {sym}",
                        details_json=json.dumps({"symbol": sym, "failed_tfs": failed_tfs, "issues": failed_issues}),
                        event_time_utc=now,
                    )
                )
                db.commit()
                try:
                    await telegram_notifier.notify_system_guardrail(
                        alert_type="WEEKLY_DQ_PAIR_BLOCKED",
                        title=f"Pair Blocked: {sym} Failed Weekly Data Quality",
                        details=reason,
                        action_taken=f"{sym} blocked from AI Strategy Lab until clean backfill passes DQ",
                        severity="WARNING",
                        bypass_dedup=False,
                        bypass_category_check=True,
                    )
                except Exception as tg_exc:
                    logger.debug(f"Weekly DQ Telegram alert note: {tg_exc}")
            else:
                if sym in get_dq_blocked_pairs(cfg):
                    clear_dq_blocked_pair(db, cfg, sym, now_dt=now)
                    unblocked.append(sym)
        except Exception as exc:
            err_msg = f"Weekly backfill exception for {sym}: {exc}"
            logger.warning(err_msg)
            set_dq_blocked_pair(db, cfg, sym, reason=err_msg, issues=[str(exc)], now_dt=now)
            newly_blocked.append(sym)
            results[sym] = {"status": "ERROR", "error": str(exc)}

    cfg.last_weekly_backfill_date_utc = date_str
    cfg.updated_at_utc = now
    db.commit()

    return {
        "ran": True,
        "date_utc": date_str,
        "pairs_processed": target_pairs,
        "newly_blocked": newly_blocked,
        "unblocked": unblocked,
        "dq_blocked_pairs": get_dq_blocked_pairs(cfg),
        "results": results,
    }


ai_research_scheduler = AIResearchScheduler()
