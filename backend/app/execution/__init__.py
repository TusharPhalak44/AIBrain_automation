"""AIBrain V5 Module B — Unified Parameterised Execution Engine.

Provides:
  - Standard `Strategy` Protocol & `Signal` contract
  - Built-in & Gemini PRE_TRIGGER strategy adapters
  - Parameterised Entry, Stop-Loss, and Target rule engines
  - Pure-function Exit Profiles (`next_sl`, `step_exit_profile`, `enforce_monotonic_sl`)
    shared verbatim between live `PositionManager` and `StrategyBacktester`.
"""

from backend.app.execution.strategy_protocol import Signal, Strategy, validate_strategy_params
from backend.app.execution.strategy_adapters import (
    STRATEGY_REGISTRY,
    CryptoVolatilitySqueezeStrategy,
    EMAPullbackStrategy,
    GeminiPreTriggerStrategy,
    LiquiditySweepFVGStrategy,
    SessionBreakoutStrategy,
    get_strategy,
    list_strategies,
)
from backend.app.execution.trade_rules import (
    EntryRuleConfig,
    SLRuleConfig,
    TPRuleConfig,
    build_parameterised_trade_plan,
    compute_entry_plan,
    compute_stop_loss,
    compute_targets,
    size_position_lots,
)
from backend.app.execution.exit_profiles import (
    ExitProfileConfig,
    ExitStepResult,
    PositionState,
    enforce_monotonic_sl,
    next_sl,
    step_exit_profile,
)

__all__ = [
    "Signal",
    "Strategy",
    "validate_strategy_params",
    "STRATEGY_REGISTRY",
    "LiquiditySweepFVGStrategy",
    "SessionBreakoutStrategy",
    "EMAPullbackStrategy",
    "CryptoVolatilitySqueezeStrategy",
    "GeminiPreTriggerStrategy",
    "get_strategy",
    "list_strategies",
    "EntryRuleConfig",
    "SLRuleConfig",
    "TPRuleConfig",
    "compute_entry_plan",
    "compute_stop_loss",
    "compute_targets",
    "build_parameterised_trade_plan",
    "size_position_lots",
    "PositionState",
    "ExitProfileConfig",
    "ExitStepResult",
    "enforce_monotonic_sl",
    "next_sl",
    "step_exit_profile",
]
