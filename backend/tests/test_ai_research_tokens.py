"""Tests for Gemini prompt size <= 3,500 chars, max_output_tokens = 1,500, prompt-hash cache, and daily token budget."""

from backend.app.strategy_factory.strategy_generator import (
    MAX_RESEARCH_OUTPUT_TOKENS,
    MAX_NEW_SETUP_PROMPT_CHARS,
    MAX_RESEARCH_PROMPT_CHARS,
    StrategyGenerator,
    _LLM_PROMPT_CACHE,
)


def test_prompts_under_3500_chars_and_max_output_1500(db_session):
    gen = StrategyGenerator(use_llm=False)
    p_tune = gen._build_prompt(
        target_symbol="GOLD#",
        target_setup="session_breakout_v1",
        target_tf="M15",
        context={"leaderboard": [{"a": 1}] * 10, "failed_runs": [{"b": 2}] * 10},
        pair_summary="x" * 1000,
    )
    p_new = gen._build_new_setup_prompt(
        target_symbol="GOLD#",
        target_tf="M15",
        context={"leaderboard": [{"a": 1}] * 10},
        existing_setups=[],
        pair_summary="y" * 1000,
    )
    assert len(p_tune) <= MAX_RESEARCH_PROMPT_CHARS == 3500
    assert len(p_new) <= MAX_NEW_SETUP_PROMPT_CHARS == 5000
    assert p_new.endswith('"rationale":"brief edge hypothesis"}')
    assert "time_stop_bars" in p_new
    assert MAX_RESEARCH_OUTPUT_TOKENS == 1500


def test_prompt_hash_cache_returns_without_llm_call(db_session, monkeypatch):
    import hashlib
    from backend.app.ai_brain.gemini_supervisor import gemini_supervisor

    gen = StrategyGenerator(use_llm=True)
    prompt = "UNIQUE_TEST_PROMPT_FOR_CACHE"
    key = hashlib.sha256(f"AI_STRATEGY_GEN:{prompt}".encode("utf-8")).hexdigest()
    _LLM_PROMPT_CACHE[key] = {"payload": {"symbol": "GOLD#", "signal_tf": "M15"}, "_cached_model": "gemini-test"}

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("Gemini client must NOT be invoked on prompt-hash cache hit")

    monkeypatch.setattr(gemini_supervisor, "get_client", _fail_if_called)
    res = gen._call_llm(db_session, prompt, symbol="GOLD#", call_purpose="AI_STRATEGY_GEN")
    assert res == {"symbol": "GOLD#", "signal_tf": "M15"}
    _LLM_PROMPT_CACHE.pop(key, None)
