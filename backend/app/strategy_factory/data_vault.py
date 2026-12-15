"""Physical Holdout Data Vault for Strategy Factory (AIBrain V5 Module C / Phase 4).

Requirement #1 (Physical Holdout Lock):
  - Splits historical OHLCV chronologically into:
      * Development slice: [0 .. 80%) = 60% In-Sample + 20% Walk-Forward OOS
      * Sealed Holdout slice: [80% .. 100%) (final 20%)
  - `DevelopmentDataHandle` physically receives ONLY bars strictly before `holdout_start_utc`.
    It holds NO reference to the holdout DataFrame or parent vault — making it physically
    impossible for the optimizer or walk-forward evaluator to read holdout bars.
  - `HoldoutVault.unlock_once(...)`:
      1. Enforces EXACTLY ONE holdout evaluation per `combo_hash`, ever (checked both
         against persistent `backtest_results` rows across ALL runs and in-memory).
      2. Logs every holdout unlock into `factory_runs.holdout_access_log_json`.
      3. Returns a `HoldoutSlice` tagged with `eval_start_utc` so trades are strictly
         scored inside the holdout window.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

from backend.app.core.clock_sync import now_utc
from backend.app.data_layer.data_quality import generate_data_quality_report
from backend.app.strategy_lab.ohlcv_cache import resample_ohlcv


class HoldoutAccessViolationError(PermissionError):
    """Raised when optimizer or walk-forward code attempts to read sealed holdout bars."""


class HoldoutAlreadyConsumedError(PermissionError):
    """Raised when a combination attempts a second holdout evaluation (single-shot policy)."""


@dataclass(frozen=True)
class WalkForwardFold:
    """One chronological expanding-window walk-forward fold with embargo gap."""

    fold_index: int
    train_start_utc: datetime
    train_end_utc: datetime
    embargo_bars: int
    oos_start_utc: datetime
    oos_end_utc: datetime
    train_df: pd.DataFrame
    oos_eval_df: pd.DataFrame  # includes warmup prefix; trades scored strictly >= oos_start_utc
    htf_train: Dict[str, pd.DataFrame]
    htf_oos: Dict[str, pd.DataFrame]


@dataclass(frozen=True)
class HoldoutSlice:
    """Unlocked final-20% holdout dataset returned ONCE per combination."""

    combo_hash: str
    eval_start_utc: datetime
    holdout_end_utc: datetime
    holdout_bars_count: int
    eval_df: pd.DataFrame  # includes warmup prefix; trades strictly opened >= eval_start_utc
    htf_dfs: Dict[str, pd.DataFrame]


def _ensure_utc_df(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["time"] = pd.to_datetime(out["time"], utc=True)
    out = out.sort_values("time").drop_duplicates(subset=["time"]).reset_index(drop=True)
    if "spread" not in out.columns:
        out["spread"] = 0
    if "tick_volume" not in out.columns:
        out["tick_volume"] = 100
    return out


def _build_htf_from_slice(df: pd.DataFrame, timeframe: str, htf_dfs: Optional[Dict[str, pd.DataFrame]], cutoff_ts: Optional[pd.Timestamp] = None) -> Dict[str, pd.DataFrame]:
    tf_up = timeframe.upper()
    tf_rank = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H2": 120, "H4": 240, "D1": 1440}
    src_rank = tf_rank.get(tf_up, 15)
    views: Dict[str, pd.DataFrame] = {tf_up: df.copy()}
    if htf_dfs:
        for k, v in htf_dfs.items():
            if v is not None and not v.empty:
                cp = _ensure_utc_df(v)
                if cutoff_ts is not None:
                    cp = cp[cp["time"] < cutoff_ts].reset_index(drop=True)
                views[k.upper()] = cp
    for target_tf in ("M15", "H1", "H4", "D1"):
        if target_tf not in views and tf_rank[target_tf] >= src_rank and not df.empty:
            views[target_tf] = resample_ohlcv(df, target_tf)
    return views


def _to_py_utc(ts: Any) -> datetime:
    dt = pd.Timestamp(ts).to_pydatetime()
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class DevelopmentDataHandle:
    """Physically isolated handle exposing ONLY pre-holdout bars (`[0 .. holdout_start_utc)`).

    Holds ZERO reference to the holdout bars or the parent `HoldoutVault`.
    Passed to the search-space generator, Optuna optimizer, and walk-forward evaluator.
    """

    def __init__(
        self,
        *,
        symbol: str,
        timeframe: str,
        dev_df: pd.DataFrame,
        is_end_idx: int,
        holdout_start_utc: datetime,
        htf_dev: Dict[str, pd.DataFrame],
        data_version: str,
    ) -> None:
        self.symbol = symbol.upper()
        self.timeframe = timeframe.upper()
        self._dev_df = dev_df.copy().reset_index(drop=True)
        self._is_end_idx = int(is_end_idx)
        self.holdout_start_utc = holdout_start_utc
        self._htf_dev = {k: v.copy().reset_index(drop=True) for k, v in htf_dev.items()}
        self.data_version = data_version

        # Invariant check: no bar in dev_df may touch or cross holdout_start_utc
        if not self._dev_df.empty:
            max_ts = _to_py_utc(self._dev_df["time"].iloc[-1])
            if max_ts >= self.holdout_start_utc:
                raise HoldoutAccessViolationError(
                    f"DevelopmentDataHandle invariant violated: max bar {max_ts} >= holdout_start {self.holdout_start_utc}"
                )

    @property
    def dev_bar_count(self) -> int:
        return len(self._dev_df)

    @property
    def is_bar_count(self) -> int:
        return self._is_end_idx

    def assert_not_holdout(self, ts: datetime) -> None:
        t = ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
        if t >= self.holdout_start_utc:
            raise HoldoutAccessViolationError(
                f"Blocked attempt to access timestamp {t.isoformat()} >= holdout boundary {self.holdout_start_utc.isoformat()}"
            )

    def get_is_slice(self) -> Tuple[pd.DataFrame, Dict[str, pd.DataFrame], datetime, datetime]:
        """Return the first ~60% in-sample search slice."""
        is_df = self._dev_df.iloc[: self._is_end_idx].copy().reset_index(drop=True)
        is_end_ts = pd.Timestamp(is_df["time"].iloc[-1])
        htf_is = {k: v[v["time"] <= is_end_ts].copy().reset_index(drop=True) for k, v in self._htf_dev.items()}
        return is_df, htf_is, _to_py_utc(is_df["time"].iloc[0]), _to_py_utc(is_df["time"].iloc[-1])

    def get_dev_df(self) -> Tuple[pd.DataFrame, Dict[str, pd.DataFrame]]:
        """Return full development slice (strictly < holdout_start_utc)."""
        return self._dev_df.copy(), {k: v.copy() for k, v in self._htf_dev.items()}

    def get_anchored_wf_folds(
        self,
        n_folds: int = 3,
        embargo_bars: int = 24,
        warmup_bars: int = 80,
    ) -> List[WalkForwardFold]:
        """Build chronological anchored walk-forward folds strictly inside `[0 .. dev_end)`.

        Expanding train window starts at bar 0; each fold advances past an embargo gap
        of `embargo_bars` (>= max_holding_period) so overlapping trades never leak across folds.
        """
        n_dev = len(self._dev_df)
        wf_start_base = self._is_end_idx
        wf_span = n_dev - wf_start_base
        if wf_span < 30:
            # Fallback if dataset is short: use last 25% of dev_df for WF OOS
            wf_start_base = max(warmup_bars + embargo_bars + 10, int(n_dev * 0.70))
            wf_span = n_dev - wf_start_base

        eff_folds = max(1, min(int(n_folds), max(1, wf_span // 20)))
        step = max(1, wf_span // eff_folds)
        folds: List[WalkForwardFold] = []

        for f_idx in range(eff_folds):
            oos_start_idx = wf_start_base + f_idx * step
            oos_end_idx = n_dev if f_idx == eff_folds - 1 else min(n_dev, oos_start_idx + step)
            train_end_idx = max(warmup_bars, oos_start_idx - int(embargo_bars))
            if oos_end_idx - oos_start_idx < 10 or train_end_idx < 30:
                continue

            train_df = self._dev_df.iloc[:train_end_idx].copy().reset_index(drop=True)
            eval_prefix_start = max(0, oos_start_idx - int(warmup_bars))
            oos_eval_df = self._dev_df.iloc[eval_prefix_start:oos_end_idx].copy().reset_index(drop=True)

            train_end_ts = pd.Timestamp(train_df["time"].iloc[-1])
            oos_start_utc = _to_py_utc(self._dev_df["time"].iloc[oos_start_idx])
            oos_end_utc = _to_py_utc(self._dev_df["time"].iloc[oos_end_idx - 1])
            oos_end_ts = pd.Timestamp(self._dev_df["time"].iloc[oos_end_idx - 1])

            htf_train = {k: v[v["time"] <= train_end_ts].copy().reset_index(drop=True) for k, v in self._htf_dev.items()}
            htf_oos = {k: v[v["time"] <= oos_end_ts].copy().reset_index(drop=True) for k, v in self._htf_dev.items()}

            folds.append(
                WalkForwardFold(
                    fold_index=f_idx,
                    train_start_utc=_to_py_utc(train_df["time"].iloc[0]),
                    train_end_utc=_to_py_utc(train_df["time"].iloc[-1]),
                    embargo_bars=int(embargo_bars),
                    oos_start_utc=oos_start_utc,
                    oos_end_utc=oos_end_utc,
                    train_df=train_df,
                    oos_eval_df=oos_eval_df,
                    htf_train=htf_train,
                    htf_oos=htf_oos,
                )
            )
        return folds


class HoldoutVault:
    """Sealed custodian of the final 20% holdout dataset.

    Enforces:
      - Data quality check passed BEFORE creating any slices.
      - Optimizer/WF only ever receive `DevelopmentDataHandle` (no holdout reference).
      - Each `combo_hash` may unlock holdout AT MOST ONCE, ever (DB + memory guard).
      - Every unlock is permanently appended to `factory_runs.holdout_access_log_json`.
    """

    def __init__(
        self,
        *,
        symbol: str,
        timeframe: str,
        dev_handle: DevelopmentDataHandle,
        sealed_holdout_eval_df: pd.DataFrame,
        sealed_holdout_htf: Dict[str, pd.DataFrame],
        holdout_start_utc: datetime,
        holdout_end_utc: datetime,
        holdout_bars_count: int,
        data_version: str,
        quality_report: Dict[str, Any],
    ) -> None:
        self.symbol = symbol.upper()
        self.timeframe = timeframe.upper()
        self._dev_handle = dev_handle
        self.__holdout_eval_df = sealed_holdout_eval_df
        self.__holdout_htf = sealed_holdout_htf
        self.holdout_start_utc = holdout_start_utc
        self.holdout_end_utc = holdout_end_utc
        self.holdout_bars_count = int(holdout_bars_count)
        self.data_version = data_version
        self.quality_report = quality_report
        self._unlocked_hashes: set[str] = set()

    @classmethod
    def from_dataframe(
        cls,
        df: pd.DataFrame,
        *,
        symbol: str,
        timeframe: str = "M15",
        htf_dfs: Optional[Dict[str, pd.DataFrame]] = None,
        is_frac: float = 0.60,
        holdout_frac: float = 0.20,
        warmup_bars: int = 80,
        strict_quality: bool = True,
    ) -> "HoldoutVault":
        """Validate OHLCV quality and seal the final `holdout_frac` (default 20%) chronologically."""
        if df is None or len(df) < 120:
            raise ValueError(f"HoldoutVault requires at least 120 bars; got {0 if df is None else len(df)}.")
        if not (0.10 <= holdout_frac <= 0.40):
            raise ValueError(f"holdout_frac must be within [0.10, 0.40]; got {holdout_frac}.")

        clean_df = _ensure_utc_df(df)
        qrep = generate_data_quality_report(
            clean_df,
            symbol=symbol,
            timeframe=timeframe,
            source="FACTORY_VAULT",
            persist=False,
            allow_auto_sort=True,
        )
        if strict_quality and not qrep.passed:
            raise ValueError(f"OHLCV data quality gate failed for factory vault: {'; '.join(qrep.issues)}")

        n = len(clean_df)
        holdout_start_idx = max(60, int(round(n * (1.0 - holdout_frac))))
        is_end_idx = max(40, min(holdout_start_idx - 20, int(round(n * is_frac))))

        holdout_start_ts = pd.Timestamp(clean_df["time"].iloc[holdout_start_idx])
        holdout_start_utc = _to_py_utc(holdout_start_ts)
        holdout_end_utc = _to_py_utc(clean_df["time"].iloc[-1])

        dev_df = clean_df.iloc[:holdout_start_idx].copy().reset_index(drop=True)
        htf_dev = _build_htf_from_slice(dev_df, timeframe, htf_dfs, cutoff_ts=holdout_start_ts)

        eval_prefix_start = max(0, holdout_start_idx - int(warmup_bars))
        holdout_eval_df = clean_df.iloc[eval_prefix_start:].copy().reset_index(drop=True)
        htf_holdout = _build_htf_from_slice(clean_df, timeframe, htf_dfs, cutoff_ts=None)

        data_ver = qrep.data_hash or hashlib.sha256(
            f"{symbol}|{timeframe}|{n}|{clean_df['time'].iloc[0]}|{clean_df['time'].iloc[-1]}".encode("utf-8")
        ).hexdigest()[:24]

        dev_handle = DevelopmentDataHandle(
            symbol=symbol,
            timeframe=timeframe,
            dev_df=dev_df,
            is_end_idx=is_end_idx,
            holdout_start_utc=holdout_start_utc,
            htf_dev=htf_dev,
            data_version=data_ver,
        )
        return cls(
            symbol=symbol,
            timeframe=timeframe,
            dev_handle=dev_handle,
            sealed_holdout_eval_df=holdout_eval_df,
            sealed_holdout_htf=htf_holdout,
            holdout_start_utc=holdout_start_utc,
            holdout_end_utc=holdout_end_utc,
            holdout_bars_count=n - holdout_start_idx,
            data_version=data_ver,
            quality_report=qrep.to_dict(),
        )

    @property
    def development(self) -> DevelopmentDataHandle:
        """Return the physically isolated pre-holdout handle for optimizer & walk-forward."""
        return self._dev_handle

    def unlock_once(
        self,
        *,
        combo_hash: str,
        combination_id: Optional[int],
        run_id: Optional[int],
        db: Any = None,
        caller: str = "strategy_factory.holdout_gate",
    ) -> HoldoutSlice:
        """Unlock the final 20% holdout ONCE for a validated combination and log access in `factory_runs`.

        Raises `HoldoutAlreadyConsumedError` if this `combo_hash` has EVER been evaluated on
        the holdout in this run or any prior run in MySQL.
        """
        if combo_hash in self._unlocked_hashes:
            raise HoldoutAlreadyConsumedError(
                f"Holdout already consumed in-session for combo_hash={combo_hash}; single-shot policy forbids retry."
            )

        if db is not None:
            from backend.app.db.models import Combination, FactoryBacktestResult, FactoryRun

            prior_q = (
                db.query(FactoryBacktestResult.id)
                .join(Combination, Combination.id == FactoryBacktestResult.combination_id)
                .filter(
                    Combination.combo_hash == combo_hash,
                    FactoryBacktestResult.window_type == "HOLDOUT",
                )
            )
            if prior_q.first() is not None:
                raise HoldoutAlreadyConsumedError(
                    f"Holdout already evaluated previously in DB for combo_hash={combo_hash}; "
                    "a combination gets exactly ONE holdout evaluation, ever."
                )

            if run_id is not None:
                run_row = db.query(FactoryRun).filter(FactoryRun.id == run_id).first()
                if run_row is not None:
                    try:
                        access_log = json.loads(run_row.holdout_access_log_json or "[]")
                    except Exception:
                        access_log = []
                    access_log.append(
                        {
                            "combo_hash": combo_hash,
                            "combination_id": combination_id,
                            "caller": caller,
                            "accessed_at_utc": now_utc().isoformat(),
                            "holdout_start_utc": self.holdout_start_utc.isoformat(),
                            "holdout_end_utc": self.holdout_end_utc.isoformat(),
                            "holdout_bars": self.holdout_bars_count,
                        }
                    )
                    run_row.holdout_access_log_json = json.dumps(access_log)
                    db.flush()

        self._unlocked_hashes.add(combo_hash)
        return HoldoutSlice(
            combo_hash=combo_hash,
            eval_start_utc=self.holdout_start_utc,
            holdout_end_utc=self.holdout_end_utc,
            holdout_bars_count=self.holdout_bars_count,
            eval_df=self.__holdout_eval_df.copy(),
            htf_dfs={k: v.copy() for k, v in self.__holdout_htf.items()},
        )
