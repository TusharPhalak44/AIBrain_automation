"""A local `import json` inside a function makes `json` local to the WHOLE function.

Any use before that line, or on a path that skips it, then raises UnboundLocalError. That crashed a GOLD# scan on
21 Dec right after Gemini returned EXECUTE_MARKET.
"""
import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
MODULE_LEVEL = {"json", "asyncio", "logging", "math", "time"}
FILES = ["ai_brain/scheduler.py", "ai_brain/gate_chain.py", "ai_brain/position_manager.py",
         "mt5_bridge/deal_reconciler.py", "mt5_bridge/order_executor.py", "core/risk_governor.py"]


@pytest.mark.parametrize("rel", FILES)
def test_live_path_functions_do_not_reimport_module_level_names(rel):
    tree = ast.parse((APP / rel).read_text(encoding="utf-8"))
    top = {(a.asname or a.name).split(".")[0] for n in tree.body if isinstance(n, ast.Import) for a in n.names}
    bad = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for n in ast.walk(fn):
                if isinstance(n, ast.Import):
                    for a in n.names:
                        name = (a.asname or a.name).split(".")[0]
                        if name in top and name in MODULE_LEVEL:
                            bad.append(f"{fn.name}:{n.lineno} import {name}")
    assert not bad, bad
