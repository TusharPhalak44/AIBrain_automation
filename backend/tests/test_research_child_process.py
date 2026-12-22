"""Background AI research runs in its own process, on the same (test) database, never on the live one."""
import os

import pytest

from backend.app.db.models import AIStrategyProposal
from backend.app.strategy_factory import cycle_process
from backend.app.strategy_factory.research_scheduler import AIResearchScheduler
from backend.tests.test_ai_invented_setups import _sample_valid_dsl


async def test_research_cycle_runs_in_a_child_process_on_the_test_database(db_session):
    sched = AIResearchScheduler()
    sched.use_subprocess = True
    raw = _sample_valid_dsl(name="Child Process Probe")
    try:
        out = await sched.run_single_cycle_async(db_session, override_dsl_raw=raw, force_execute=False)
    finally:
        if sched._cycle_process is not None:
            sched._cycle_process.shutdown(terminate=True)

    assert out["status"] == "QUEUED_FOR_REVIEW", out
    assert out["research_pid"] != os.getpid()
    # The child started with the test database in its environment, so even its import-time bootstrap stayed off live
    assert out["research_env_db"] == db_session.get_bind().url.database
    db_session.expire_all()
    # The child wrote to the test database this session reads
    assert db_session.query(AIStrategyProposal).filter_by(id=out["proposal_id"]).count() == 1


def test_child_refuses_a_database_it_was_not_given(monkeypatch):
    monkeypatch.setattr(cycle_process, "_expected_db", "xm_trading_v2_test_other")
    with pytest.raises(RuntimeError, match="refused"):
        cycle_process._run_cycle_in_child({})


async def test_injected_generator_keeps_the_in_process_path(db_session, monkeypatch):
    from backend.app.strategy_factory.strategy_generator import StrategyGenerator

    sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    sched.use_subprocess = True
    calls = []
    monkeypatch.setattr(sched, "run_single_cycle", lambda db, **kw: calls.append(kw) or {"status": "OK"})
    assert (await sched.run_single_cycle_async(db_session))["status"] == "OK"
    assert calls and sched._cycle_process is None
