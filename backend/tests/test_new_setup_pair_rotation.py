"""New-setup research rotates pairs instead of always picking the alphabetically first one."""
from backend.app.db.models import AIStrategyProposal
from backend.app.strategy_factory.research_scheduler import select_next_research_target

PAIRS = ["AUDUSD#", "GOLD#", "USDJPY#"]


def _invented(db, sym, n, start):
    for i in range(n):
        db.add(AIStrategyProposal(
            proposal_hash=f"{start + i:064x}", symbol=sym, timeframe="M5", setup_type="ai_dsl_rot",
            strategy_id="ai_dsl_rot", spec_json="{}", rationale="rotation test", status="TESTED",
            created_by="LLM_NEW_SETUP",
        ))
    db.commit()


def _pick(db, mode):
    return select_next_research_target(db, pairs=PAIRS, setups=["ema_pullback_v1"], timeframes=["M5"], cycle_mode=mode)[0]


def test_new_setup_cycles_go_to_the_pair_with_fewest_invented_setups(db_session):
    db_session.query(AIStrategyProposal).filter_by(created_by="LLM_NEW_SETUP").delete()
    db_session.commit()
    try:
        assert _pick(db_session, "NEW_SETUP") == "AUDUSD#"
        _invented(db_session, "AUDUSD#", 3, 0xA000)
        _invented(db_session, "GOLD#", 1, 0xB000)
        assert _pick(db_session, "NEW_SETUP") == "USDJPY#"
        _invented(db_session, "USDJPY#", 2, 0xC000)
        assert _pick(db_session, "NEW_SETUP") == "GOLD#"
        # TUNE keeps the family coverage-gap logic
        assert _pick(db_session, "TUNE") == "AUDUSD#"
    finally:
        db_session.query(AIStrategyProposal).filter_by(created_by="LLM_NEW_SETUP").delete()
        db_session.commit()
