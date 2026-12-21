"""Strategy Signal Bus & Conflict Arbiter (AIBrain V4 Phase 2).

Single coordination layer between all signal producers:
- Assigned sandbox strategies (`SANDBOX_STRATEGY`)
- Built-in strategies (`BUILTIN_STRATEGY`)
- Gemini Stage A trade plans (`GEMINI_PLAN`)
- Deterministic fallback when Gemini is unavailable (`DETERMINISTIC_FALLBACK`)

Guarantees:
1. Explicit Target/SL precedence: M15 structural targets from `swing_structure_engine`
   are authoritative when valid; strategy-provided SL/TP are retained strictly as hints
   and never silently override structural targets.
2. Dedupe: same `(symbol, direction, mode)` within `dedupe_window_bars` bars merge into
   one candidate, keeping best geometry and recording `supporting_strategies`.
3. Conflict resolution: opposite directions on the same symbol -> `WAIT` unless one
   side's score exceeds the other by `conflict_score_margin` AND aligns with
   `htf_consensus`. Every conflict is audited in `strategy_conflicts`.
4. Scalp vs Swing policy: configurable (`SWING_OWNS_DIRECTION` default, `ALLOW_INDEPENDENT`,
   `SWING_ONLY`). The 1-position-per-symbol lock still applies downstream in `GateChain`.
5. One ARMED TradePlan per `(symbol, mode)`: newer plans mark prior ARMED plans
   `SUPERSEDED` (never two live plans fighting).
6. Expectancy-priority ranking: remaining valid candidates rank by rolling strategy
   expectancy (neutral `0.0` until Phase 3 scorecards have sufficient history), then
   score/confidence and planned RR.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import StrategyConflict, TradePlan

logger = logging.getLogger(__name__)

VALID_SCALP_SWING_POLICIES = ("SWING_OWNS_DIRECTION", "ALLOW_INDEPENDENT", "SWING_ONLY")
VALID_SIGNAL_SOURCES = ("SANDBOX_STRATEGY", "BUILTIN_STRATEGY", "GEMINI_PLAN", "DETERMINISTIC_FALLBACK")


def _planned_rr(direction: str, entry: float, sl: float, tp: float) -> float:
    if entry <= 0 or sl <= 0 or tp <= 0:
        return 0.0
    if direction.upper() == "BUY":
        if not (sl < entry < tp):
            return 0.0
        risk = entry - sl
        reward = tp - entry
    else:
        if not (sl > entry > tp):
            return 0.0
        risk = sl - entry
        reward = entry - tp
    return round(reward / risk, 4) if risk > 1e-9 else 0.0


def _bar_distance(
    bar_time_a: Optional[str],
    bar_time_b: Optional[str],
    bar_index_a: Optional[int],
    bar_index_b: Optional[int],
    timeframe: str = "M15",
) -> int:
    """Compute distance in bars between two signals (deterministic)."""
    if bar_index_a is not None and bar_index_b is not None:
        return abs(int(bar_index_a) - int(bar_index_b))
    if not bar_time_a or not bar_time_b:
        return 0
    if str(bar_time_a) == str(bar_time_b):
        return 0
    tf_sec = {
        "M1": 60,
        "M5": 300,
        "M15": 900,
        "M30": 1800,
        "H1": 3600,
        "H2": 7200,
        "H4": 14400,
        "D1": 86400,
    }.get((timeframe or "M15").upper(), 900)
    try:
        t1 = datetime.fromisoformat(str(bar_time_a).replace("Z", "+00:00"))
        t2 = datetime.fromisoformat(str(bar_time_b).replace("Z", "+00:00"))
        return int(round(abs((t1 - t2).total_seconds()) / tf_sec))
    except Exception:
        return 9999


@dataclass
class SignalCandidate:
    """Normalized signal emitted onto the internal Signal Bus."""

    symbol: str
    mode: str  # SCALP or SWING
    direction: str  # BUY or SELL
    source: str = "SANDBOX_STRATEGY"  # SANDBOX_STRATEGY, BUILTIN_STRATEGY, GEMINI_PLAN, DETERMINISTIC_FALLBACK
    strategy_id: Optional[int] = None
    strategy_name: str = "Unknown"
    timeframe: str = "M15"
    bar_time: Optional[str] = None
    bar_index: Optional[int] = None
    entry: float = 0.0
    sl: float = 0.0
    tp1: float = 0.0
    tp2: float = 0.0
    score: float = 0.50
    confidence: float = 0.50
    features: Dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    signal_id: str = ""
    # Hint preservation for explicit Target/SL precedence audit
    strategy_hint_sl: Optional[float] = None
    strategy_hint_tp1: Optional[float] = None
    strategy_hint_tp2: Optional[float] = None
    target_source: str = "UNRESOLVED"

    def __post_init__(self) -> None:
        self.mode = (self.mode or "SCALP").upper()
        self.direction = (self.direction or "BUY").upper()
        self.source = (self.source or "SANDBOX_STRATEGY").upper()
        if not self.signal_id:
            raw = f"{self.symbol}|{self.mode}|{self.direction}|{self.source}|{self.strategy_id}|{self.bar_time}|{round(self.entry, 5)}"
            self.signal_id = f"sig_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"

    def planned_rr(self) -> float:
        return _planned_rr(self.direction, self.entry, self.sl, self.tp2 or self.tp1)

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "strategy_id": self.strategy_id,
            "strategy_name": self.strategy_name,
            "source": self.source,
            "symbol": self.symbol,
            "mode": self.mode,
            "direction": self.direction,
            "timeframe": self.timeframe,
            "bar_time": self.bar_time,
            "entry": round(float(self.entry), 6),
            "sl": round(float(self.sl), 6),
            "tp1": round(float(self.tp1), 6),
            "tp2": round(float(self.tp2), 6),
            "planned_rr": self.planned_rr(),
            "score": round(float(self.score), 4),
            "confidence": round(float(self.confidence), 4),
            "target_source": self.target_source,
            "strategy_hint_sl": self.strategy_hint_sl,
            "strategy_hint_tp1": self.strategy_hint_tp1,
            "strategy_hint_tp2": self.strategy_hint_tp2,
            "reason": self.reason,
        }


@dataclass
class ArbiterDecision:
    """Structured output of StrategyArbiter persisted in audit trail & TradeLedger."""

    decision: str  # PROCEED or WAIT
    selected: Optional[SignalCandidate] = None
    supporting_strategies: List[Dict[str, Any]] = field(default_factory=list)
    strategy_ids: List[int] = field(default_factory=list)
    all_candidates_count: int = 0
    deduped_count: int = 0
    conflict_detected: bool = False
    conflict_id: Optional[int] = None
    conflict_reason: Optional[str] = None
    scalp_swing_policy: str = "SWING_OWNS_DIRECTION"
    target_precedence_log: List[Dict[str, Any]] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision": self.decision,
            "selected": self.selected.to_summary_dict() if self.selected else None,
            "supporting_strategies": self.supporting_strategies,
            "strategy_ids": self.strategy_ids,
            "all_candidates_count": self.all_candidates_count,
            "deduped_count": self.deduped_count,
            "conflict_detected": self.conflict_detected,
            "conflict_id": self.conflict_id,
            "conflict_reason": self.conflict_reason,
            "scalp_swing_policy": self.scalp_swing_policy,
            "target_precedence_log": self.target_precedence_log,
            "reason": self.reason,
        }


def _targets_view(short_horizon_targets: Optional[Dict[str, Any]]) -> Tuple[bool, float, float, float]:
    """(valid, sl, tp1, tp2) from `compute_short_horizon_targets` output.

    Key names must match the engine's: a mismatch here once disabled target precedence everywhere except unit tests.
    """
    sh = short_horizon_targets or {}
    valid = bool(sh.get("valid_target"))
    sl = float(sh.get("candidate_sl") or 0.0)
    return valid, sl, float(sh.get("candidate_tp1") or 0.0), float(sh.get("candidate_tp2") or 0.0)


class StrategyArbiter:
    """Deterministic Signal Bus Arbiter resolving overlaps, conflicts, and Target/SL precedence."""

    def __init__(self) -> None:
        # Recent accepted signal memory per (base_sym, mode, direction) for cross-bar dedupe
        self._recent_signals: Dict[Tuple[str, str, str], SignalCandidate] = {}

    def clear_recent_cache(self) -> None:
        self._recent_signals.clear()

    def apply_target_precedence(
        self,
        candidate: SignalCandidate,
        short_horizon_targets: Optional[Dict[str, Any]],
    ) -> Tuple[SignalCandidate, Dict[str, Any]]:
        """
        Enforce fixed Target/SL precedence:
        1. Authoritative M15 structure targets (`short_horizon_targets` from `swing_structure_engine`)
           when valid and matching candidate direction.
        2. Candidate-provided SL/TP are preserved in `strategy_hint_*` and used ONLY as fallback
           when authoritative M15 structure targets are unavailable or invalid.
        """
        # Preserve original hints once
        if candidate.strategy_hint_sl is None and candidate.sl > 0:
            candidate.strategy_hint_sl = float(candidate.sl)
        if candidate.strategy_hint_tp1 is None and candidate.tp1 > 0:
            candidate.strategy_hint_tp1 = float(candidate.tp1)
        if candidate.strategy_hint_tp2 is None and candidate.tp2 > 0:
            candidate.strategy_hint_tp2 = float(candidate.tp2)

        log_entry: Dict[str, Any] = {
            "signal_id": candidate.signal_id,
            "source": candidate.source,
            "hint_sl": candidate.strategy_hint_sl,
            "hint_tp1": candidate.strategy_hint_tp1,
            "hint_tp2": candidate.strategy_hint_tp2,
        }

        sh = short_horizon_targets or {}
        sh_valid, sh_sl, sh_tp1, sh_tp2 = _targets_view(sh)
        # Targets are computed per mode and direction; never apply SWING geometry to a SCALP (or BUY to a SELL).
        sh_matches = (not sh.get("mode") or str(sh["mode"]).upper() == candidate.mode) and (
            not sh.get("direction") or str(sh["direction"]).upper() == candidate.direction
        )
        sh_entry = float(candidate.entry or sh.get("entry") or 0.0)

        # Verify M15 structural geometry matches candidate direction
        m15_geom_ok = False
        if sh_matches and sh_valid and sh_entry > 0 and sh_sl > 0 and sh_tp1 > 0 and sh_tp2 > 0:
            if candidate.direction == "BUY":
                m15_geom_ok = sh_sl < sh_entry < sh_tp1 <= sh_tp2
            else:
                m15_geom_ok = sh_sl > sh_entry > sh_tp1 >= sh_tp2

        if m15_geom_ok:
            candidate.entry = sh_entry
            candidate.sl = sh_sl
            candidate.tp1 = sh_tp1
            candidate.tp2 = sh_tp2
            candidate.target_source = "M15_STRUCTURE"
            log_entry["authoritative_source"] = "M15_STRUCTURE"
            log_entry["applied_sl"] = sh_sl
            log_entry["applied_tp1"] = sh_tp1
            log_entry["applied_tp2"] = sh_tp2
        else:
            # Keep the candidate's targets, but a stop inside the structural noise floor is widened to it (lots are
            # sized from the final stop, so the money at risk is unchanged). The R:R gate then accepts or rejects.
            wider = 0.0 < sh_sl < candidate.sl if candidate.direction == "BUY" else sh_sl > candidate.sl > 0
            if sh_matches and wider:
                log_entry["sl_widened_from"] = float(candidate.sl)
                candidate.sl = sh_sl
            candidate.target_source = "CANDIDATE_FALLBACK"
            log_entry["authoritative_source"] = "CANDIDATE_FALLBACK"
            log_entry["applied_sl"] = float(candidate.sl)
            log_entry["applied_tp1"] = float(candidate.tp1)
            log_entry["applied_tp2"] = float(candidate.tp2)

        return candidate, log_entry

    def build_deterministic_fallback_candidate(
        self,
        symbol: str,
        mode: str,
        htf_consensus: str,
        entry: float,
        short_horizon_targets: Optional[Dict[str, Any]],
        bar_time: Optional[str] = None,
        timeframe: str = "M15",
    ) -> Optional[SignalCandidate]:
        """
        Deterministic fallback candidate when Gemini is unavailable/off.
        Requires clear directional HTF consensus (BULLISH or BEARISH) and valid M15 structure targets.
        Makes ZERO Gemini calls.
        """
        htf_u = str(htf_consensus or "NEUTRAL").upper()
        if htf_u not in ("BULLISH", "BEARISH"):
            return None
        direction = "BUY" if htf_u == "BULLISH" else "SELL"
        sh = short_horizon_targets or {}
        sh_valid, sl, tp1, tp2 = _targets_view(sh)
        if not sh_valid:
            return None
        if entry <= 0 or sl <= 0 or tp1 <= 0 or tp2 <= 0:
            return None
        rr = _planned_rr(direction, entry, sl, tp2)
        if rr <= 0:
            return None

        cand = SignalCandidate(
            symbol=symbol,
            mode=mode.upper(),
            direction=direction,
            source="DETERMINISTIC_FALLBACK",
            strategy_id=None,
            strategy_name="Deterministic HTF+M15 Fallback",
            timeframe=timeframe,
            bar_time=bar_time,
            entry=entry,
            sl=sl,
            tp1=tp1,
            tp2=tp2,
            score=0.65,
            confidence=0.65,
            features={
                "htf_consensus": htf_u,
                "adr_used_pct": float(sh.get("adr_used_pct", 0.0) or 0.0),
                "dealing_range_pct": float(sh.get("dealing_range_pct", 50.0) or 50.0),
            },
            reason=f"Deterministic fallback: {htf_u} HTF consensus with valid M15 structural targets (RR={rr:.2f}).",
            target_source="M15_STRUCTURE",
        )
        return cand

    def supersede_armed_plans(
        self,
        db: Session,
        symbol: str,
        mode: str,
        reason: str = "Superseded by newer ARMED plan",
        also_supersede_opposite_mode: bool = False,
    ) -> int:
        """
        Enforce single ARMED TradePlan per (symbol, mode).
        Marks prior ARMED plans as SUPERSEDED (never EXPIRED) so two live plans never fight.
        """
        base_sym = symbol.rstrip("#").upper()
        mode_u = (mode or "SCALP").upper()
        armed_plans = db.query(TradePlan).filter(TradePlan.status == "ARMED").all()
        count = 0
        for p in armed_plans:
            if p.symbol.rstrip("#").upper() != base_sym:
                continue
            if also_supersede_opposite_mode or (p.mode or "").upper() == mode_u:
                p.status = "SUPERSEDED"
                p.invalidation_reason = reason
                count += 1
        if count > 0:
            db.flush()
        return count

    def arbitrate(
        self,
        candidates: List[SignalCandidate],
        htf_consensus: str = "NEUTRAL",
        short_horizon_targets: Union[None, Dict[str, Any], Callable[[SignalCandidate], Optional[Dict[str, Any]]]] = None,
        active_swing_direction: Optional[str] = None,
        scalp_swing_policy: str = "SWING_OWNS_DIRECTION",
        dedupe_window_bars: int = 2,
        conflict_score_margin: float = 0.20,
        strategy_expectancies: Optional[Dict[int, float]] = None,
        db: Optional[Session] = None,
        bar_time: Optional[str] = None,
        remember_recent: bool = False,
    ) -> ArbiterDecision:
        """
        Coordinate all normalized SignalCandidates for a symbol on a closed bar.

        `short_horizon_targets` may be a callable `candidate -> targets`, so every candidate is measured against
        structure computed for its own mode, direction and entry.

        Steps:
        1. Apply fixed Target/SL precedence (M15 structure authoritative over hints).
        2. Deduplicate same `(symbol, direction, mode)` within `dedupe_window_bars` bars,
           preserving best geometry and collecting `supporting_strategies`.
        3. Enforce `scalp_swing_policy` (SWING_OWNS_DIRECTION | ALLOW_INDEPENDENT | SWING_ONLY).
        4. Resolve opposite-direction conflict (`BUY` vs `SELL`):
           - Default `WAIT` unless winning side beats losing side by >= `conflict_score_margin`
             AND aligns with `htf_consensus`.
           - Persist `StrategyConflict` row if `db` is supplied.
        5. Rank remaining candidates by rolling strategy expectancy (neutral `0.0` default),
           then score/confidence and planned RR.
        """
        policy = (scalp_swing_policy or "SWING_OWNS_DIRECTION").upper()
        if policy not in VALID_SCALP_SWING_POLICIES:
            policy = "SWING_OWNS_DIRECTION"

        if not candidates:
            return ArbiterDecision(
                decision="WAIT",
                scalp_swing_policy=policy,
                reason="No candidate signals supplied.",
            )

        htf_u = str(htf_consensus or "NEUTRAL").upper()
        exp_map = strategy_expectancies or {}

        # Step 1: Target/SL precedence
        precedence_log: List[Dict[str, Any]] = []
        processed: List[SignalCandidate] = []
        for c in candidates:
            sh_c = short_horizon_targets(c) if callable(short_horizon_targets) else short_horizon_targets
            c_upd, p_log = self.apply_target_precedence(c, sh_c)
            processed.append(c_upd)
            precedence_log.append(p_log)

        # Optional cross-bar dedupe against recently remembered signals
        if remember_recent and dedupe_window_bars > 0:
            augmented: List[SignalCandidate] = list(processed)
            for c in processed:
                key = (c.symbol.rstrip("#").upper(), c.mode, c.direction)
                prev = self._recent_signals.get(key)
                if prev is not None and prev.signal_id != c.signal_id:
                    dist = _bar_distance(c.bar_time, prev.bar_time, c.bar_index, prev.bar_index, c.timeframe)
                    if dist <= dedupe_window_bars:
                        augmented.append(prev)
            processed = augmented

        # Step 2: Dedupe same (base_symbol, mode, direction) within dedupe_window_bars
        deduped_groups: List[Tuple[SignalCandidate, List[SignalCandidate]]] = []
        for c in processed:
            c_base = c.symbol.rstrip("#").upper()
            merged = False
            for idx, (rep, members) in enumerate(deduped_groups):
                if (
                    rep.symbol.rstrip("#").upper() == c_base
                    and rep.mode == c.mode
                    and rep.direction == c.direction
                    and _bar_distance(c.bar_time, rep.bar_time, c.bar_index, rep.bar_index, c.timeframe) <= max(0, int(dedupe_window_bars))
                ):
                    members.append(c)
                    # Keep best-geometry candidate (M15_STRUCTURE first, then highest planned RR, then highest score)
                    best = max(
                        members,
                        key=lambda m: (
                            1 if m.target_source == "M15_STRUCTURE" else 0,
                            m.planned_rr(),
                            float(m.score),
                            float(m.confidence),
                        ),
                    )
                    deduped_groups[idx] = (best, members)
                    merged = True
                    break
            if not merged:
                deduped_groups.append((c, [c]))

        deduped_candidates = [g[0] for g in deduped_groups]
        group_members_map: Dict[str, List[SignalCandidate]] = {g[0].signal_id: g[1] for g in deduped_groups}

        # Step 3: Enforce Scalp vs Swing policy
        effective_swing_dir = active_swing_direction.upper() if active_swing_direction else None
        if not effective_swing_dir:
            swing_cands = [c for c in deduped_candidates if c.mode == "SWING"]
            if swing_cands:
                swing_dirs = {c.direction for c in swing_cands}
                if len(swing_dirs) == 1:
                    effective_swing_dir = next(iter(swing_dirs))

        filtered_candidates: List[SignalCandidate] = []
        for c in deduped_candidates:
            if policy == "SWING_ONLY" and c.mode == "SCALP":
                continue
            if policy == "SWING_OWNS_DIRECTION" and c.mode == "SCALP" and effective_swing_dir:
                if c.direction != effective_swing_dir:
                    continue
            filtered_candidates.append(c)

        if not filtered_candidates:
            return ArbiterDecision(
                decision="WAIT",
                all_candidates_count=len(candidates),
                deduped_count=len(deduped_candidates),
                scalp_swing_policy=policy,
                target_precedence_log=precedence_log,
                reason=f"All candidates filtered by scalp_swing_policy={policy} (active_swing_dir={effective_swing_dir}).",
            )

        # Step 4: Opposite-direction conflict resolution
        buys = [c for c in filtered_candidates if c.direction == "BUY"]
        sells = [c for c in filtered_candidates if c.direction == "SELL"]
        conflict_detected = bool(buys and sells)
        conflict_id: Optional[int] = None
        conflict_reason: Optional[str] = None

        if conflict_detected:
            best_buy = max(buys, key=lambda c: (float(c.score), float(c.confidence), c.planned_rr()))
            best_sell = max(sells, key=lambda c: (float(c.score), float(c.confidence), c.planned_rr()))
            diff = float(best_buy.score) - float(best_sell.score)
            winning_dir: Optional[str] = None
            conflict_decision = "WAIT"

            if diff >= float(conflict_score_margin) and htf_u == "BULLISH":
                winning_dir = "BUY"
                conflict_decision = "PROCEED"
                conflict_reason = (
                    f"BUY score ({best_buy.score:.2f}) exceeded SELL ({best_sell.score:.2f}) by "
                    f"{diff:.2f} >= {conflict_score_margin:.2f} AND aligned with BULLISH HTF consensus."
                )
            elif (-diff) >= float(conflict_score_margin) and htf_u == "BEARISH":
                winning_dir = "SELL"
                conflict_decision = "PROCEED"
                conflict_reason = (
                    f"SELL score ({best_sell.score:.2f}) exceeded BUY ({best_buy.score:.2f}) by "
                    f"{-diff:.2f} >= {conflict_score_margin:.2f} AND aligned with BEARISH HTF consensus."
                )
            else:
                conflict_reason = (
                    f"Opposite BUY (max score {best_buy.score:.2f}) vs SELL (max score {best_sell.score:.2f}) "
                    f"conflict on {filtered_candidates[0].symbol}; margin {abs(diff):.2f} vs required {conflict_score_margin:.2f} "
                    f"with HTF={htf_u} -> WAIT."
                )

            if db is not None:
                try:
                    row = StrategyConflict(
                        symbol=filtered_candidates[0].symbol,
                        bar_time=bar_time or filtered_candidates[0].bar_time,
                        htf_consensus=htf_u,
                        buy_candidates_json=json.dumps([b.to_summary_dict() for b in buys]),
                        sell_candidates_json=json.dumps([s.to_summary_dict() for s in sells]),
                        decision=conflict_decision,
                        winning_direction=winning_dir,
                        reason=conflict_reason,
                        created_at_utc=now_utc(),
                    )
                    db.add(row)
                    db.commit()
                    db.refresh(row)
                    conflict_id = row.id
                except Exception as exc:
                    logger.warning(f"Failed to persist StrategyConflict row: {exc}")

            if conflict_decision == "WAIT":
                return ArbiterDecision(
                    decision="WAIT",
                    all_candidates_count=len(candidates),
                    deduped_count=len(deduped_candidates),
                    conflict_detected=True,
                    conflict_id=conflict_id,
                    conflict_reason=conflict_reason,
                    scalp_swing_policy=policy,
                    target_precedence_log=precedence_log,
                    reason=conflict_reason,
                )

            filtered_candidates = buys if winning_dir == "BUY" else sells

        # Step 5: Priority ranking by rolling strategy expectancy (neutral 0.0 if unknown)
        def _rank_key(c: SignalCandidate) -> Tuple[float, float, float, float]:
            exp_val = float(exp_map.get(c.strategy_id, 0.0)) if c.strategy_id is not None else 0.0
            return (exp_val, float(c.score), float(c.confidence), c.planned_rr())

        selected = max(filtered_candidates, key=_rank_key)
        members = group_members_map.get(selected.signal_id, [selected])

        supporting = []
        seen_keys = set()
        strategy_ids: List[int] = []
        for m in members:
            mk = (m.strategy_id, m.strategy_name, m.source, m.bar_time)
            if mk not in seen_keys:
                seen_keys.add(mk)
                supporting.append({
                    "signal_id": m.signal_id,
                    "strategy_id": m.strategy_id,
                    "strategy_name": m.strategy_name,
                    "source": m.source,
                    "bar_time": m.bar_time,
                    "score": round(float(m.score), 4),
                })
            if m.strategy_id is not None and int(m.strategy_id) not in strategy_ids:
                strategy_ids.append(int(m.strategy_id))

        if remember_recent:
            key = (selected.symbol.rstrip("#").upper(), selected.mode, selected.direction)
            self._recent_signals[key] = selected

        return ArbiterDecision(
            decision="PROCEED",
            selected=selected,
            supporting_strategies=supporting,
            strategy_ids=strategy_ids,
            all_candidates_count=len(candidates),
            deduped_count=len(deduped_candidates),
            conflict_detected=conflict_detected,
            conflict_id=conflict_id,
            conflict_reason=conflict_reason,
            scalp_swing_policy=policy,
            target_precedence_log=precedence_log,
            reason=(
                conflict_reason
                if conflict_reason
                else f"Selected {selected.direction} {selected.mode} from {selected.source} ({selected.strategy_name}) with {len(supporting)} supporting signal(s)."
            ),
        )


strategy_arbiter = StrategyArbiter()
