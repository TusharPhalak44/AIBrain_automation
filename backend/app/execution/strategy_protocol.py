"""Standard Strategy Protocol & Signal Contract (AIBrain V5 Module B / Phase 3).

Plan Section 4.1:
    class Strategy(Protocol):
        id: str            # e.g. "ema_pullback_v1"
        params_schema: dict  # name -> {type, min, max, step, default}
        def signal(self, features: dict, bars: dict[str, DataFrame], params: dict) -> Signal | None: ...
    # Signal = {direction, entry_type: MARKET|LIMIT, entry_price, invalidation_price, reason, archetype}
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional, Protocol, runtime_checkable
import pandas as pd


@dataclass
class Signal:
    """Canonical deterministic signal emitted by any Strategy implementation."""

    direction: str  # "BUY" | "SELL"
    entry_type: str  # "MARKET" | "LIMIT" | "STOP"
    entry_price: float
    invalidation_price: float
    reason: str
    archetype: str = "TREND_CONTINUATION"
    mode: str = "SCALP"  # "SCALP" | "SWING"
    strategy_id: str = ""
    confidence: float = 0.70
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@runtime_checkable
class Strategy(Protocol):
    """Unified Strategy Protocol implemented by built-ins, user scripts, and Gemini PRE_TRIGGER."""

    id: str
    params_schema: Dict[str, Dict[str, Any]]

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        ...


def validate_strategy_params(
    params_schema: Dict[str, Dict[str, Any]],
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge user/factory params with schema defaults and enforce min/max/type bounds."""
    resolved: Dict[str, Any] = {}
    provided = params or {}
    for name, spec in (params_schema or {}).items():
        ptype = spec.get("type", "float")
        default = spec.get("default")
        raw = provided.get(name, default)
        if ptype == "int":
            val: Any = int(round(float(raw)))
            if "min" in spec:
                val = max(int(spec["min"]), val)
            if "max" in spec:
                val = min(int(spec["max"]), val)
        elif ptype == "float":
            val = float(raw)
            if "min" in spec:
                val = max(float(spec["min"]), val)
            if "max" in spec:
                val = min(float(spec["max"]), val)
        elif ptype == "bool":
            val = bool(raw)
        elif ptype == "choice":
            choices = spec.get("choices") or []
            val = raw if (not choices or raw in choices) else default
        else:
            val = raw
        resolved[name] = val
    return resolved
