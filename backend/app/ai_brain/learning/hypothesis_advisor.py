"""Gemini Hypothesis & Explanation Advisor (AIBrain V4 Phase 3.4).

HONESTY & SAFETY RULES:
- Gemini is NEVER trained or fine-tuned by this app.
- Gemini NEVER promotes a rule, modifies risk, or edits parameters.
- Gemini ONLY receives aggregated, leak-free statistics + surviving deterministic miner
  hypotheses (`assert_no_feature_leakage` enforced on inputs) and produces:
    1. A plain-language trading lesson summarizing the statistical finding.
    2. A suggested whitelisted JSON rule (validated by `rule_engine.validate_whitelisted_rule`).
    3. Optional extra whitelisted hypotheses which MUST re-enter `pattern_miner.mine_patterns`
       for full chronological split + bootstrap CI + BH FDR validation before anything moves.
- Works 100% deterministically offline when Gemini is disabled or unavailable.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from backend.app.ai_brain.learning.feature_store import assert_no_feature_leakage
from backend.app.ai_brain.rule_engine import rule_engine

logger = logging.getLogger(__name__)


def _format_condition_human(cond: Dict[str, Any]) -> str:
    if "all" in cond and isinstance(cond["all"], list):
        return " AND ".join(_format_condition_human(sub) for sub in cond["all"])
    return f"{cond.get('field')} {cond.get('op')} {cond.get('value')}"


def advise_on_mined_hypotheses(
    symbol: str,
    mode: str,
    surviving_hypotheses: List[Dict[str, Any]],
    aggregated_pre_entry_summary: Optional[Dict[str, Any]] = None,
    use_gemini: bool = False,
) -> Dict[str, Any]:
    """
    Produce plain-language lessons and whitelisted rule suggestions for surviving hypotheses.
    Strictly validates inputs against outcome leakage and outputs against rule whitelist.
    """
    if aggregated_pre_entry_summary:
        assert_no_feature_leakage(aggregated_pre_entry_summary, context_label="advisor_summary")

    lessons: List[Dict[str, Any]] = []
    extra_hypotheses: List[Dict[str, Any]] = []

    for h in surviving_hypotheses:
        cond = h.get("condition")
        if not isinstance(cond, dict):
            continue
        ok, err = rule_engine.validate_whitelisted_rule(cond)
        if not ok:
            logger.warning(f"Advisor rejected non-whitelisted hypothesis condition: {err}")
            continue

        human_cond = _format_condition_human(cond)
        support = int(h.get("support_total", 0))
        exp_in = float(h.get("expectancy_inside_r", 0.0))
        lift = float(h.get("lift_r", 0.0))
        q_val = float(h.get("fdr_q_value", 1.0))

        lesson_text = (
            f"[{symbol} {mode}] Statistically validated filter candidate ({human_cond}): "
            f"n={support} historical setups averaged {exp_in:+.2f}R (OOS lift {lift:+.2f}R, BH FDR q={q_val:.4f}). "
            f"Stage in SHADOW to verify counterfactual benefit before LIVE enforcement."
        )
        lessons.append({
            "hypothesis_id": h.get("hypothesis_id"),
            "condition": cond,
            "action": {"decision": "WAIT"},
            "lesson_text": lesson_text,
            "source": "DETERMINISTIC_ADVISOR",
        })

    # Optional Gemini explanation enrichment (never promotes or bypasses validation)
    if use_gemini and lessons:
        try:
            from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
            from backend.app.core.config import settings
            from backend.app.ai_brain.usage_tracker import record_gemini_usage
            import time as _time
            client, _ = gemini_supervisor.get_client()
            if client is not None:
                fast_model = (settings.LLM_FAST_MODEL or "gemini-3.5-flash-lite").strip().removeprefix("models/")
                prompt = (
                    "You are a quantitative risk analyst. Given ONLY these validated pre-entry subgroup statistics "
                    f"for {symbol} ({mode}), write concise 1-sentence trading lessons and optional extra whitelisted "
                    "pre-entry hypotheses (fields allowed: session, htf_bias_conflict, spread_pct_of_sl, sl_atr_mult, "
                    "adr_used_pct, dealing_range_pct, minutes_to_news, planned_rr, atr_percentile, consecutive_losses). "
                    "Return JSON: {\"lessons\": [{\"hypothesis_id\": str, \"lesson_text\": str}], \"extra_hypotheses\": []}.\n"
                    f"Hypotheses: {json.dumps(surviving_hypotheses[:5])}"
                )
                t0 = _time.perf_counter()
                resp = client.models.generate_content(
                    model=fast_model,
                    contents=prompt,
                )
                record_gemini_usage(
                    db=None,
                    model_id=fast_model,
                    call_purpose="AUTOPSY_SUMMARY",
                    response=resp,
                    latency_ms=int((_time.perf_counter() - t0) * 1000),
                    symbol=symbol,
                )
                raw_txt = (getattr(resp, "text", None) or "").strip()
                if raw_txt.startswith("```"):
                    raw_txt = raw_txt.strip("`").replace("json\n", "", 1).strip()
                parsed = json.loads(raw_txt)
                if isinstance(parsed, dict):
                    llm_map = {
                        str(item.get("hypothesis_id")): str(item.get("lesson_text", ""))
                        for item in (parsed.get("lessons") or [])
                        if isinstance(item, dict) and item.get("lesson_text")
                    }
                    for l_item in lessons:
                        hid = str(l_item.get("hypothesis_id"))
                        if hid in llm_map and llm_map[hid]:
                            l_item["lesson_text"] = llm_map[hid][:500]
                            l_item["source"] = "GEMINI_ADVISOR"
                    for eh in (parsed.get("extra_hypotheses") or [])[:5]:
                        if isinstance(eh, dict):
                            v_ok, _ = rule_engine.validate_whitelisted_rule(eh)
                            if v_ok:
                                extra_hypotheses.append(eh)
        except Exception as exc:
            logger.debug(f"Gemini hypothesis advisor fallback to deterministic: {exc}")

    return {
        "lessons": lessons,
        "extra_hypotheses": extra_hypotheses,
    }
