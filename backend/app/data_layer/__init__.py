"""AIBrain V5 Module A — Unified Data Layer.

Provides:
  - Parquet historical bar store partitioned by symbol/timeframe/year (UTC, M1..D1, 3y chunked backfill)
  - Data quality audit reports (`data_quality_reports`) gating all backtests
  - Time-of-day spread & symbol commission/swap cost history (`spread_cost_profiles`, `symbol_cost_specs`)
  - Leak-free shared feature pipeline `compute_features(bars_by_tf, as_of_time)`
"""

from backend.app.data_layer.bar_store import (
    BAR_COLUMNS,
    SUPPORTED_TIMEFRAMES,
    ParquetBarStore,
    parquet_bar_store,
)
from backend.app.data_layer.data_quality import (
    QualityReportSummary,
    generate_data_quality_report,
)
from backend.app.data_layer.cost_history import (
    CostHistoryService,
    cost_history_service,
)
from backend.app.data_layer.feature_pipeline import (
    compute_features,
    slice_closed_bars_as_of,
)

__all__ = [
    "BAR_COLUMNS",
    "SUPPORTED_TIMEFRAMES",
    "ParquetBarStore",
    "parquet_bar_store",
    "QualityReportSummary",
    "generate_data_quality_report",
    "CostHistoryService",
    "cost_history_service",
    "compute_features",
    "slice_closed_bars_as_of",
]
