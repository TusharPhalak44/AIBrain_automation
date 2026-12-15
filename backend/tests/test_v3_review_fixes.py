"""Regression tests for the V3 code-review fixes.

Pure-Python tests (no MT5, no MySQL): backtest look-ahead, sandbox module-hopping.
"""

import pandas as pd
import pytest

from backend.app.strategy_lab.backtester import StrategyBacktester
from backend.app.strategy_lab.sandbox import validate_strategy_ast


# ---------------------------------------------------------------------------
# Backtester: higher-timeframe bars must be FULLY CLOSED at the decision time
# ---------------------------------------------------------------------------
def _h4_views():
    opens = pd.date_range("2026-01-05 00:00", periods=6, freq="4h", tz="UTC")
    df = pd.DataFrame({"time": opens, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5})
    return {"H4": df}


def test_slice_closed_excludes_forming_htf_bar():
    views = _h4_views()
    decision = pd.Timestamp("2026-01-05 10:00", tz="UTC")  # H4 bar opened 08:00 is still forming (closes 12:00)
    out = StrategyBacktester._slice_closed(views, "H4", decision)
    assert out["time"].iloc[-1] == pd.Timestamp("2026-01-05 04:00", tz="UTC")

    # The legacy open-time slicer leaks the forming bar (documents why it must not be used for decisions)
    legacy = StrategyBacktester._slice_strict_past(views["H4"], decision)
    assert pd.Timestamp("2026-01-05 08:00", tz="UTC") in set(legacy["time"])


def test_slice_closed_includes_bar_exactly_at_its_close():
    views = _h4_views()
    decision = pd.Timestamp("2026-01-05 12:00", tz="UTC")  # the 08:00 bar closes exactly now
    out = StrategyBacktester._slice_closed(views, "H4", decision)
    assert out["time"].iloc[-1] == pd.Timestamp("2026-01-05 08:00", tz="UTC")


def test_slice_closed_missing_or_empty_views_return_none():
    decision = pd.Timestamp("2026-01-05 12:00", tz="UTC")
    assert StrategyBacktester._slice_closed({}, "H4", decision) is None
    assert StrategyBacktester._slice_closed(None, "H4", decision) is None
    assert StrategyBacktester._slice_closed(_h4_views(), "H1", decision) is None


# ---------------------------------------------------------------------------
# Sandbox: module-hopping through numpy/pandas internals must be rejected
# ---------------------------------------------------------------------------
_TEMPLATE = "def evaluate(df, params):\n    {body}\n    return None\n"


@pytest.mark.parametrize(
    "body",
    [
        "np.sys.modules",
        "pd.compat.os.system('id')",
        "pd.core.common",
        "np.testing.assert_equal(1, 1)",
        "np.f2py.run_main([])",
        "np.distutils",
        "np.lib.npyio.os.system('id')",
        "pd.util.testing",
        "pd.api.types",
        "pd.HDFStore('/tmp/x.h5')",
        "pd.ExcelWriter('/tmp/x.xlsx')",
        "df.plot()",
        "pd.eval('1+1')",
        "df.query('close > 1')",
        "df.eval('close + 1')",
        "s = '{0.__class__}'.format(df)",
        "getattr(df, '__class__')",
    ],
)
def test_sandbox_blocks_escape_vectors(body):
    ok, msg, _ = validate_strategy_ast(_TEMPLATE.format(body=body))
    assert ok is False, f"Escape vector was allowed: {body} ({msg})"


@pytest.mark.parametrize(
    "body",
    [
        "x = df['close'].rolling(5).mean()",
        "x = np.mean(df['close'].values) + pd.Series([1]).sum()",
    ],
)
def test_sandbox_still_allows_normal_indicator_code(body):
    ok, msg, _ = validate_strategy_ast(_TEMPLATE.format(body=body))
    assert ok is True, msg


def test_builtin_strategies_still_validate():
    from backend.app.strategy_lab import builtin_strategies as b

    names = [n for n in dir(b) if n.startswith("STRATEGY_") and isinstance(getattr(b, n), str)]
    assert names, "expected built-in strategy sources"
    for n in names:
        ok, msg, _ = validate_strategy_ast(getattr(b, n))
        assert ok is True, f"{n}: {msg}"
