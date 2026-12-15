"""AIBrain V5 Modules C & D — Automated Strategy Factory & Results DB."""

from backend.app.strategy_factory.data_vault import (
    DevelopmentDataHandle,
    HoldoutAccessViolationError,
    HoldoutAlreadyConsumedError,
    HoldoutSlice,
    HoldoutVault,
    WalkForwardFold,
)
from backend.app.strategy_factory.factory import (
    FACTORY_MAX_STATUS,
    FORBIDDEN_FACTORY_STATUSES,
    FactoryValidationConfig,
    StrategyFactory,
)
from backend.app.strategy_factory.metrics import (
    apply_fdr_across_trials,
    bootstrap_expectancy_ci,
    compute_deflated_sharpe_ratio,
    compute_monthly_profit_concentration,
    compute_window_metrics,
    monte_carlo_max_dd_r,
)
from backend.app.strategy_factory.search_space import (
    CombinationSpec,
    compute_combo_hash,
    generate_coarse_grid,
    generate_param_neighbors,
    run_optuna_tpe_refinement,
)
from backend.app.strategy_factory.promotion_manager import (
    InvalidStageTransitionError,
    ManualApprovalRequiredError,
    PromotionCriteriaNotMetError,
    PromotionManager,
    PromotionPolicyConfig,
    expected_live_confirmation_phrase,
    get_active_live_combinations,
    get_combination_status,
    promotion_manager,
    record_shadow_signal,
    resolve_shadow_signal,
)
from backend.app.strategy_factory.worker import (
    evaluate_combination_window,
    run_parallel_evaluations,
)

__all__ = [
    "DevelopmentDataHandle",
    "HoldoutVault",
    "HoldoutSlice",
    "WalkForwardFold",
    "HoldoutAccessViolationError",
    "HoldoutAlreadyConsumedError",
    "CombinationSpec",
    "compute_combo_hash",
    "generate_coarse_grid",
    "generate_param_neighbors",
    "run_optuna_tpe_refinement",
    "bootstrap_expectancy_ci",
    "compute_deflated_sharpe_ratio",
    "compute_monthly_profit_concentration",
    "compute_window_metrics",
    "monte_carlo_max_dd_r",
    "apply_fdr_across_trials",
    "evaluate_combination_window",
    "run_parallel_evaluations",
    "FactoryValidationConfig",
    "StrategyFactory",
    "FACTORY_MAX_STATUS",
    "FORBIDDEN_FACTORY_STATUSES",
    "PromotionPolicyConfig",
    "PromotionManager",
    "promotion_manager",
    "ManualApprovalRequiredError",
    "PromotionCriteriaNotMetError",
    "InvalidStageTransitionError",
    "expected_live_confirmation_phrase",
    "get_active_live_combinations",
    "get_combination_status",
    "record_shadow_signal",
    "resolve_shadow_signal",
]
