"""AIBrain V4 Phase 3 Statistically Honest Learning Engine Package.

Components:
- feature_store: Versioned pre-entry feature store (`trade_features`) with strict outcome separation.
- counterfactual_simulator: Shadow simulation of blocked setups with exact backtester/PositionManager exit parity.
- pattern_miner: Deterministic single & 2-feature conjunction hypothesis miner with chronological
  train/val/test split + embargo gap + bootstrap 95% CI + permutation p-value + Benjamini-Hochberg FDR.
- hypothesis_advisor: Gemini explanation & hypothesis proposer (proposals always return to deterministic miner).
- lifecycle_manager: CANDIDATE -> SHADOW -> LIVE -> DEPRECATED lifecycle + over-filtering & contradiction rails.
- scorecard_engine: Rolling expectancy ± CI scorecards, bounded adaptive risk [0.25, 1.0], and live_edge_gate.
- param_optimizer: Anchored walk-forward optimizer over whitelisted parameters with stability checks.
- lessons_memory: Token-budgeted top-K validated lessons + nearest-neighbor few-shot trade retrieval.
- nightly_job: Reproducible off-peak learning pipeline writing `learning_runs` records.
"""
