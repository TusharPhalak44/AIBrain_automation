"""Phase 7 Hardening Acceptance Tests.

Covers:
  1. Operational metrics aggregation (`collect_operational_metrics` & `/api/system/metrics`):
     orders, rejects, deterministic gate hits, alerts, RiskGovernor, LLM daily spend & backups.
  2. Ledger-vs-Broker divergence detector (`check_ledger_broker_divergence` & `/api/system/divergence-check`):
     broker-only, ledger-only, naked SL=0, volume mismatch, `SystemHealthEvent` logging, and Telegram CRITICAL alert.
  3. End-to-end SHA-256-verified MySQL + Parquet backup, verify, restore round-trip, tamper rejection,
     and safety lock against overwriting live `xm_trading_v2` without `allow_live_db=True`.
  4. Windows VPS HTTPS-only deployment kit verification (loopback bind, TLS/HSTS, firewall lock, zero secrets).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.engine import make_url

from backend.app.api.server import create_app
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.backup_restore import (
    create_full_backup,
    list_backups,
    restore_full_backup,
    verify_backup_bundle,
)
from backend.app.core.clock_sync import now_utc
from backend.app.core.hardening import (
    check_ledger_broker_divergence,
    collect_operational_metrics,
)
from backend.app.db.models import (
    OperatorRule,
    SystemHealthEvent,
    TradeFeature,
    TradeLedger,
)
from backend.app.db.session import get_db


def _make_client(db_session) -> TestClient:
    test_app = create_app(enable_lifespan_tasks=False)
    test_app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(test_app, headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})


def test_operational_metrics_counts_orders_rejects_and_gate_hits(db_session):
    now = now_utc()

    # Seed recent orders: 1 OPEN, 1 CLOSED, 1 FAILED with gate_result_json
    db_session.add_all(
        [
            TradeLedger(
                account_type="DEMO",
                symbol="GOLD#",
                direction="BUY",
                lots=Decimal("0.05"),
                entry_price=Decimal("2650.00"),
                sl=Decimal("2640.00"),
                tp1=Decimal("2665.00"),
                tp2=Decimal("2680.00"),
                status="OPEN",
                position_id=71001,
                opened_at_utc=now,
            ),
            TradeLedger(
                account_type="DEMO",
                symbol="EURUSD#",
                direction="SELL",
                lots=Decimal("0.10"),
                entry_price=Decimal("1.0850"),
                sl=Decimal("1.0880"),
                tp1=Decimal("1.0800"),
                tp2=Decimal("1.0760"),
                status="CLOSED",
                position_id=71002,
                opened_at_utc=now,
                closed_at_utc=now,
            ),
            TradeLedger(
                account_type="DEMO",
                symbol="GBPUSD#",
                direction="BUY",
                lots=Decimal("0.05"),
                entry_price=Decimal("1.2700"),
                sl=Decimal("1.2660"),
                tp1=Decimal("1.2760"),
                tp2=Decimal("1.2800"),
                status="FAILED",
                gate_result_json=json.dumps({"allowed": False, "reason": "SPREAD_TOO_WIDE"}),
                opened_at_utc=now,
            ),
        ]
    )
    db_session.add(
        TradeFeature(
            symbol="GOLD#",
            mode="SCALP",
            direction="BUY",
            entry_time_utc=now,
            blocked_by_rule_code="NEWS_BLACKOUT_NFP",
        )
    )
    db_session.add(
        SystemHealthEvent(
            component="RISK_GOVERNOR",
            severity="WARNING",
            account_type="DEMO",
            title="DAILY_DD limit warning",
            details_json="{}",
            event_time_utc=now,
        )
    )
    db_session.commit()

    metrics = collect_operational_metrics(db_session, window_hours=24, account_type="DEMO")
    assert metrics["orders"]["total"] >= 3
    assert metrics["orders"]["open"] >= 1
    assert metrics["orders"]["closed"] >= 1
    assert metrics["orders"]["failed"] >= 1
    assert metrics["gate_hits"].get("SPREAD", 0) >= 1
    assert metrics["gate_hits"].get("NEWS", 0) >= 1
    assert metrics["gate_hits"].get("RISK_GOVERNOR", 0) >= 1
    assert metrics["rejects_total"] >= 4
    assert "risk_governor" in metrics
    assert "llm_usage_today" in metrics
    assert "backups" in metrics

    # Verify HTTP API endpoint
    client = _make_client(db_session)
    res = client.get("/api/system/metrics?window_hours=24&account_type=DEMO")
    assert res.status_code == 200
    body = res.json()
    assert body["orders"]["total"] >= 3
    assert body["gate_hits"]["SPREAD"] >= 1


@pytest.mark.asyncio
async def test_ledger_broker_divergence_detects_all_mismatches_and_alerts_telegram(db_session):
    now = now_utc()

    # Ledger has two OPEN positions:
    #  - ticket 88001: GOLD# BUY 0.10 lots, SL=2640.0 (broker will have SL=0.0 naked & 0.05 lots -> SL + volume mismatch!)
    #  - ticket 88002: EURUSD# SELL 0.05 lots, SL=1.0900 (missing at broker -> ledger_only!)
    db_session.add_all(
        [
            TradeLedger(
                account_type="DEMO",
                symbol="GOLD#",
                direction="BUY",
                lots=Decimal("0.10"),
                entry_price=Decimal("2650.00"),
                sl=Decimal("2640.00"),
                tp1=Decimal("2665.00"),
                tp2=Decimal("2680.00"),
                status="OPEN",
                position_id=88001,
                opened_at_utc=now,
            ),
            TradeLedger(
                account_type="DEMO",
                symbol="EURUSD#",
                direction="SELL",
                lots=Decimal("0.05"),
                entry_price=Decimal("1.0850"),
                sl=Decimal("1.0900"),
                tp1=Decimal("1.0800"),
                tp2=Decimal("1.0760"),
                status="OPEN",
                position_id=88002,
                opened_at_utc=now,
            ),
        ]
    )
    db_session.commit()

    # Broker has:
    #  - ticket 88001 with NAKED SL=0.0 and mismatched volume 0.05
    #  - ticket 88999 unknown broker_only position!
    broker_snapshot = [
        {
            "ticket": 88001,
            "symbol": "GOLD#",
            "direction": "BUY",
            "volume": 0.05,
            "sl": 0.0,
            "tp": 2665.0,
            "comment": "AB_deadbeef",
        },
        {
            "ticket": 88999,
            "symbol": "USDJPY#",
            "direction": "BUY",
            "volume": 0.02,
            "sl": 150.0,
            "tp": 152.0,
            "comment": "MANUAL_UNKNOWN",
        },
    ]

    mock_alert = AsyncMock(return_value=True)
    with patch(
        "backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_system_guardrail",
        new=mock_alert,
    ):
        report = await check_ledger_broker_divergence(
            db_session,
            account_type="DEMO",
            broker_positions_override=broker_snapshot,
            send_alert=True,
        )

    assert report["mt5_online"] is True
    assert report["divergence_detected"] is True
    assert report["severity"] == "CRITICAL"
    assert len(report["broker_only"]) == 1 and report["broker_only"][0]["ticket"] == 88999
    assert any(item["ticket"] == 88002 for item in report["ledger_only"])
    assert any(item["ticket"] == 88001 and item["naked_position"] is True for item in report["sl_mismatches"])
    assert any(item["ticket"] == 88001 for item in report["volume_mismatches"])
    assert mock_alert.await_count == 1

    # Confirm SystemHealthEvent persisted
    ev = (
        db_session.query(SystemHealthEvent)
        .filter(SystemHealthEvent.component == "DIVERGENCE_MONITOR")
        .order_by(SystemHealthEvent.id.desc())
        .first()
    )
    assert ev is not None
    assert ev.severity == "CRITICAL"


def test_mysql_and_parquet_backup_verify_restore_roundtrip_and_tamper_rejection(db_session, tmp_path):
    engine = db_session.get_bind()
    assert str(getattr(engine.url, "database", "")) != "xm_trading_v2", "Tests MUST NEVER touch live DB!"

    parquet_dir = tmp_path / "parquet_src"
    backup_root = tmp_path / "backups"
    restore_parquet_dir = tmp_path / "parquet_restored"

    # 1. Seed a distinct MySQL row + sample Parquet partition file
    sentinel_text = "PHASE7_BACKUP_ROUNDTRIP_SENTINEL_RULE"
    rule = OperatorRule(
        rule_text=sentinel_text,
        rule_type="DONT",
        scope_pair="GOLD#",
        scope_setup="ALL",
        scope_session="ASIA",
        matcher_json='{"scope_pair":"GOLD#","scope_session":"ASIA"}',
        created_by="phase7_test",
        active=True,
        confirmed_at_utc=now_utc(),
    )
    db_session.add(rule)
    db_session.commit()

    sample_parquet = parquet_dir / "GOLD#" / "H1" / "2025.parquet"
    sample_parquet.parent.mkdir(parents=True, exist_ok=True)
    parquet_bytes = b"PAR1_PHASE7_TEST_PAYLOAD_BYTES_1234567890_PAR1"
    sample_parquet.write_bytes(parquet_bytes)

    # 2. Create full backup & verify manifest + SHA-256 checksums
    summary = create_full_backup(
        engine,
        parquet_dir=parquet_dir,
        backup_root=backup_root,
        retention_count=5,
        label="phase7test",
    )
    assert summary["status"] == "SUCCESS"
    assert summary["tables_backed_up"] >= 10
    assert summary["parquet_files_count"] == 1
    bundle_dir = Path(summary["backup_path"])

    ok, issues, manifest = verify_backup_bundle(bundle_dir)
    assert ok is True, issues
    assert manifest is not None
    assert manifest["parquet_files_count"] == 1

    listed = list_backups(backup_root=backup_root)
    assert len(listed) == 1 and listed[0]["backup_name"] == summary["backup_name"]

    # 3. Mutate DB (delete sentinel row) & clear target Parquet dir, then restore
    db_session.query(OperatorRule).filter(OperatorRule.rule_text == sentinel_text).delete()
    db_session.commit()
    assert db_session.query(OperatorRule).filter(OperatorRule.rule_text == sentinel_text).count() == 0

    restored = restore_full_backup(
        bundle_dir,
        engine,
        target_parquet_dir=restore_parquet_dir,
        allow_live_db=False,
    )
    assert restored["status"] == "RESTORED"
    assert restored["restored_parquet_files"] == 1
    # End existing MySQL REPEATABLE READ snapshot so fresh query sees restored commit
    db_session.commit()
    db_session.expire_all()
    assert db_session.query(OperatorRule).filter(OperatorRule.rule_text == sentinel_text).count() == 1
    restored_pf = restore_parquet_dir / "GOLD#" / "H1" / "2025.parquet"
    assert restored_pf.exists() and restored_pf.read_bytes() == parquet_bytes

    # 4. Tamper with archived file -> verify & restore MUST reject with BACKUP_INTEGRITY_FAILED
    target_gz = bundle_dir / "mysql_tables" / "operator_rules.json.gz"
    target_gz.write_bytes(target_gz.read_bytes() + b"CORRUPTED")
    ok_bad, issues_bad, _ = verify_backup_bundle(bundle_dir)
    assert ok_bad is False
    assert any("Checksum mismatch" in i for i in issues_bad)
    with pytest.raises(ValueError, match="BACKUP_INTEGRITY_FAILED"):
        restore_full_backup(bundle_dir, engine, target_parquet_dir=restore_parquet_dir)

    # 5. Live DB overwrite safety lock (refuses xm_trading_v2 without allow_live_db=True)
    # Create a clean backup and mock an engine URL pointing at xm_trading_v2
    clean_summary = create_full_backup(engine, parquet_dir=parquet_dir, backup_root=backup_root, label="locktest")

    class _FakeLiveEngine:
        url = make_url("mysql+pymysql://root@127.0.0.1:3306/xm_trading_v2")

    with pytest.raises(PermissionError, match="xm_trading_v2"):
        restore_full_backup(
            Path(clean_summary["backup_path"]),
            _FakeLiveEngine(),  # type: ignore[arg-type]
            target_parquet_dir=restore_parquet_dir,
            allow_live_db=False,
        )


def test_windows_vps_https_deployment_artifacts_valid():
    repo_root = Path(__file__).resolve().parents[2]
    deploy_dir = repo_root / "deploy" / "windows_vps"
    caddyfile = (deploy_dir / "Caddyfile").read_text(encoding="utf-8")
    install_ps1 = (deploy_dir / "install_services.ps1").read_text(encoding="utf-8")
    runbook = (deploy_dir / "WINDOWS_VPS_DEPLOY.md").read_text(encoding="utf-8")

    # HTTPS-only & loopback proxy invariants
    assert "reverse_proxy 127.0.0.1:8000" in caddyfile
    assert "Strict-Transport-Security" in caddyfile
    assert "protocols tls1.2 tls1.3" in caddyfile

    # Firewall blocks external access to FastAPI 8000 & MySQL 3306; uvicorn prod cmd has no --reload
    assert "-LocalPort 8000" in install_ps1 and "-Action Block" in install_ps1
    assert "-LocalPort 3306" in install_ps1
    uvicorn_lines = [ln for ln in install_ps1.splitlines() if "uvicorn" in ln.lower()]
    assert uvicorn_lines and all("--reload" not in ln for ln in uvicorn_lines)
    assert "backend.scripts.backup_restore" in install_ps1
    assert "backup" in runbook.lower() and "https" in runbook.lower()

    # Zero secrets in deployment templates
    for content in (caddyfile, install_ps1, runbook):
        assert "AIza" not in content
        assert "AQ.Ab" not in content


def test_conftest_hard_asserts_isolated_test_db(db_session):
    from backend.tests.conftest import TEST_DB_NAME, _assert_isolated_test_db

    assert TEST_DB_NAME == "xm_trading_v2_test"
    assert str(db_session.get_bind().url.database) == "xm_trading_v2_test"
    _assert_isolated_test_db(db_session.get_bind())

    class _FakeLiveEngine:
        url = make_url("mysql+pymysql://root@127.0.0.1:3306/xm_trading_v2")

    with pytest.raises(AssertionError, match="xm_trading_v2_test"):
        _assert_isolated_test_db(_FakeLiveEngine())


@pytest.mark.asyncio
async def test_ledger_broker_divergence_gt2_passes_blocks_new_entries_until_resolved(db_session):
    from backend.app.ai_brain.gate_chain import GateCapabilities, TradeCandidate, gate_chain
    from backend.app.core.hardening import divergence_lock
    from backend.app.mt5_bridge.order_executor import order_executor

    divergence_lock.reset()
    now = now_utc()

    # Seed one OPEN ledger trade that is missing at broker (persistent divergence)
    row = TradeLedger(
        account_type="DEMO",
        symbol="GOLD#",
        direction="BUY",
        lots=Decimal("0.05"),
        initial_lots=Decimal("0.05"),
        entry_price=Decimal("2650.00"),
        sl=Decimal("2640.00"),
        tp1=Decimal("2665.00"),
        tp2=Decimal("2680.00"),
        status="OPEN",
        position_id=99101,
        opened_at_utc=now,
    )
    db_session.add(row)
    db_session.commit()

    mock_alert = AsyncMock(return_value=True)
    with patch(
        "backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_system_guardrail",
        new=mock_alert,
    ):
        # Pass 1 & Pass 2: divergence alerted, NOT yet blocking entries (>2 passes threshold)
        r1 = await check_ledger_broker_divergence(db_session, account_type="DEMO", broker_positions_override=[], send_alert=True)
        assert r1["consecutive_divergence_passes"] == 1
        assert r1["new_entries_blocked"] is False

        r2 = await check_ledger_broker_divergence(db_session, account_type="DEMO", broker_positions_override=[], send_alert=True)
        assert r2["consecutive_divergence_passes"] == 2
        assert r2["new_entries_blocked"] is False

        # Pass 3 (>2 consecutive passes): MUST BLOCK ALL NEW ENTRIES!
        r3 = await check_ledger_broker_divergence(db_session, account_type="DEMO", broker_positions_override=[], send_alert=True)
        assert r3["consecutive_divergence_passes"] == 3
        assert r3["new_entries_blocked"] is True

    blocked, reason = divergence_lock.is_blocked("DEMO")
    assert blocked is True and "DIVERGENCE_LOCK" in reason

    # 1. Verify deterministic GateChain blocks new entries while locked
    cand = TradeCandidate(
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        entry=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2680.0,
        spread_points=20,
        m15_atr_14=5.0,
        account_type="DEMO",
    )
    caps = GateCapabilities(
        check_weekend=False,
        check_session_matrix=False,
        check_news_blackout=False,
        check_open_position_lock=False,
        check_circuit_breaker=False,
        check_cooldown=False,
        check_portfolio_caps=False,
        check_risk_governor=True,
        check_spread_filter=False,
        check_zero_naked_sl=False,
        check_geometry_rr=False,
        check_lot_sizing=False,
        check_learned_rules=False,
        check_htf_counter_trend=False,
        check_friday_gap=False,
    )
    gr = gate_chain.evaluate(cand, capabilities=caps, db=db_session)
    assert gr.allowed is False
    assert gr.gate_name == "DIVERGENCE_LOCK"
    assert gr.status_code == "DIVERGENCE_BLOCKED"

    # 2. Verify OrderExecutor ALSO blocks execution while locked
    ex = await order_executor.execute_auto_order(
        symbol="GOLD#",
        mode="SCALP",
        magic=1001,
        direction="BUY",
        lots=0.05,
        entry=2650.0,
        sl=2640.0,
        tp2=2680.0,
        account_type="DEMO",
        db=db_session,
    )
    assert ex.ok is False
    assert ex.status == "DIVERGENCE_BLOCKED"

    # 3. Resolve divergence (broker matches all open DEMO ledger rows) -> lock clears immediately!
    all_open_demo = (
        db_session.query(TradeLedger)
        .filter(TradeLedger.account_type == "DEMO", TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]))
        .all()
    )
    synced_broker = [
        {
            "ticket": int(t.position_id),
            "symbol": t.symbol,
            "direction": t.direction,
            "volume": float(t.lots),
            "sl": float(t.sl),
            "tp": float(t.tp2),
        }
        for t in all_open_demo
        if int(t.position_id or 0) > 0
    ]
    r4 = await check_ledger_broker_divergence(
        db_session,
        account_type="DEMO",
        broker_positions_override=synced_broker,
        send_alert=False,
    )
    assert r4["divergence_detected"] is False
    assert r4["consecutive_divergence_passes"] == 0
    assert r4["new_entries_blocked"] is False
    assert divergence_lock.is_blocked("DEMO")[0] is False


def test_all_api_routes_require_auth_401_and_backend_binds_loopback_only(db_session):
    import re
    from backend.app.core.config import settings

    test_app = create_app(enable_lifespan_tasks=False)
    test_app.dependency_overrides[get_db] = lambda: db_session
    unauth_client = TestClient(test_app)

    openapi_paths = (test_app.openapi() or {}).get("paths") or {}
    checked = 0
    for path, ops in openapi_paths.items():
        if not path.startswith("/api"):
            continue
        concrete_path = re.sub(r"\{[^}]+\}", "1", path)
        for method_l in sorted(ops.keys()):
            method = method_l.upper()
            if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                continue
            resp = unauth_client.request(method, concrete_path)
            if path == "/api/health" and method == "GET":
                # Minimal unauthenticated health probe ONLY (no secrets, no internals)
                assert resp.status_code == 200
                body = resp.json()
                assert set(body.keys()) <= {"status", "current_time_utc", "current_time_ist", "components"}
                assert "gemini_calls" not in body and "startup_validation" not in body
            else:
                assert resp.status_code == 401, (
                    f"Unauthenticated {method} {path} returned {resp.status_code}, expected 401!"
                )
                checked += 1

    assert checked >= 50, f"Expected >=50 protected /api routes verified, got {checked}"

    # Verify backend strictly defaults & deploys on loopback 127.0.0.1 only
    assert settings.APP_HOST == "127.0.0.1"
    repo_root = Path(__file__).resolve().parents[2]
    start_bat = (repo_root / "start_24x7.bat").read_text(encoding="utf-8")
    install_ps1 = (repo_root / "deploy" / "windows_vps" / "install_services.ps1").read_text(encoding="utf-8")
    assert "--host 127.0.0.1" in start_bat and "0.0.0.0" not in start_bat
    assert "--host 127.0.0.1" in install_ps1 and "0.0.0.0" not in install_ps1


def test_backup_replicates_offsite_and_verifies_checksums(db_session, tmp_path):
    from types import SimpleNamespace
    from backend.app.core.backup_restore import replicate_backup_offsite

    engine = db_session.get_bind()
    parquet_dir = tmp_path / "parquet_src"
    backup_root = tmp_path / "local_backups"
    offsite_dir = tmp_path / "offsite_nas_share"

    sample_pf = parquet_dir / "EURUSD#" / "H1" / "2026.parquet"
    sample_pf.parent.mkdir(parents=True, exist_ok=True)
    sample_pf.write_bytes(b"PAR1_OFFSITE_REPLICATION_TEST_PAR1")

    # 1. Local backup + automatic off-VPS replication to UNC/external synced directory with SHA-256 verification
    res = create_full_backup(
        engine,
        parquet_dir=parquet_dir,
        backup_root=backup_root,
        offsite_target=str(offsite_dir),
        label="offsite",
    )
    assert res["status"] == "SUCCESS"
    assert res["offsite_copy"]["status"] == "COPIED"
    assert res["offsite_copy"]["verified"] is True
    offsite_bundle = Path(res["offsite_copy"]["target"])
    ok_off, issues_off, _ = verify_backup_bundle(offsite_bundle)
    assert ok_off is True, issues_off

    # 2. Verify rclone off-VPS transport (`rclone:b2:aibrain-backups`) uses --checksum
    captured_cmds = []

    def _fake_run(cmd, **kwargs):
        captured_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    with patch("backend.app.core.backup_restore.subprocess.run", side_effect=_fake_run):
        rc_res = replicate_backup_offsite(Path(res["backup_path"]), "rclone:b2:aibrain-backups")
    assert rc_res["status"] == "COPIED"
    assert rc_res["transport"] == "rclone"
    assert rc_res["verified"] is True
    assert captured_cmds and captured_cmds[0][0] == "rclone" and "--checksum" in captured_cmds[0]


def test_one_page_runbook_exists_with_required_procedures():
    repo_root = Path(__file__).resolve().parents[2]
    runbook_path = repo_root / "RUNBOOK.md"
    assert runbook_path.exists(), "Top-level one-page RUNBOOK.md must exist."
    text = runbook_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert 20 <= len(lines) <= 120, f"RUNBOOK.md should be a concise one-page guide (got {len(lines)} lines)."
    low = text.lower()
    assert "halt" in low and "panic" in low
    assert "safe restart" in low
    assert "restore" in low and "backup_restore" in low and "verify" in low
    assert "rollback" in low and "learning" in low


def test_approve_blocked_on_rejected_and_insufficient_data_proposals(db_session):
    from backend.app.db.models import AIStrategyProposal, Combination, CombinationLifecycle, FactoryBacktestResult, FactoryRun

    now = now_utc()
    run = FactoryRun(
        strategy_family="test:review_guard",
        symbol="GOLD#",
        timeframe="H1",
        started_at_utc=now,
        finished_at_utc=now,
        data_version="test",
        code_version_git_sha="ai-strategy-lab",
        n_trials=2,
        total_trials_cumulative=2,
        status="COMPLETED",
    )
    db_session.add(run)
    db_session.flush()

    # Case A: Combination REJECTED by Phase 4 Factory
    c_rej = Combination(
        combo_hash="a1" * 32,
        strategy_id="liquidity_sweep_fvg_v1",
        symbol="GOLD#",
        signal_tf="H1",
        trigger_tf="H1",
        params_json="{}",
        htf_filter="H4",
        session_window="LONDON",
        days_json="[0,1,2,3,4]",
        entry_rule_json="{}",
        sl_rule_json="{}",
        tp_rule_json="{}",
        exit_profile_json="{}",
        regime_filter_json="{}",
        news_filter_json="{}",
    )
    db_session.add(c_rej)
    db_session.flush()
    db_session.add(CombinationLifecycle(combination_id=c_rej.id, status="REJECTED", reason="IS_NON_POSITIVE"))
    db_session.add(
        FactoryBacktestResult(
            run_id=run.id,
            combination_id=c_rej.id,
            window_type="IS",
            trades=120,
            win_rate=Decimal("0.4000"),
            profit_factor=Decimal("0.8000"),
            expectancy_r=Decimal("-0.1200"),
        )
    )
    p_rej = AIStrategyProposal(
        proposal_hash="a1" * 32,
        symbol="GOLD#",
        timeframe="H1",
        setup_type="liquidity_sweep_fvg_v1",
        strategy_id="liquidity_sweep_fvg_v1",
        spec_json='{"symbol":"GOLD#","signal_tf":"H1"}',
        rationale="Factory-rejected proposal",
        status="TESTED",
        operator_review_status="PENDING",
        combination_id=c_rej.id,
        created_by="LLM",
        llm_model="gemini-3.6-flash",
    )

    # Case B: Tested combination with INSUFFICIENT_DATA (<100 IS trades)
    c_ins = Combination(
        combo_hash="b2" * 32,
        strategy_id="ema_pullback_v1",
        symbol="EURUSD#",
        signal_tf="H1",
        trigger_tf="H1",
        params_json="{}",
        htf_filter="H4",
        session_window="LONDON",
        days_json="[0,1,2,3,4]",
        entry_rule_json="{}",
        sl_rule_json="{}",
        tp_rule_json="{}",
        exit_profile_json="{}",
        regime_filter_json="{}",
        news_filter_json="{}",
    )
    db_session.add(c_ins)
    db_session.flush()
    db_session.add(CombinationLifecycle(combination_id=c_ins.id, status="BACKTEST_PASSED", reason="test"))
    db_session.add(
        FactoryBacktestResult(
            run_id=run.id,
            combination_id=c_ins.id,
            window_type="IS",
            trades=42,
            win_rate=Decimal("0.6000"),
            profit_factor=Decimal("2.1000"),
            expectancy_r=Decimal("0.4500"),
        )
    )
    p_ins = AIStrategyProposal(
        proposal_hash="b2" * 32,
        symbol="EURUSD#",
        timeframe="H1",
        setup_type="ema_pullback_v1",
        strategy_id="ema_pullback_v1",
        spec_json='{"symbol":"EURUSD#","signal_tf":"H1"}',
        rationale="Insufficient evidence proposal",
        status="TESTED",
        operator_review_status="PENDING",
        combination_id=c_ins.id,
        created_by="LLM",
        llm_model="gemini-3.6-flash",
    )

    # Case C: INSUFFICIENT_HISTORY / BLOCKED_NO_DATA proposal
    p_nodata = AIStrategyProposal(
        proposal_hash="c3" * 32,
        symbol="GOLD#",
        timeframe="M15",
        setup_type="session_breakout_v1",
        strategy_id="session_breakout_v1",
        spec_json='{"symbol":"GOLD#","signal_tf":"M15"}',
        rationale="Missing history",
        status="INSUFFICIENT_HISTORY",
        operator_review_status="BLOCKED_NO_DATA",
        created_by="SYSTEM_DATA_GATE",
        llm_model="DATA_GATE",
    )

    db_session.add_all([p_rej, p_ins, p_nodata])
    db_session.commit()

    client = _make_client(db_session)
    list_res = client.get("/api/ai-research/proposals?limit=50")
    assert list_res.status_code == 200
    by_id = {item["id"]: item for item in list_res.json()["items"]}
    assert by_id[p_rej.id]["can_approve"] is False
    assert by_id[p_ins.id]["can_approve"] is False
    assert by_id[p_nodata.id]["can_approve"] is False

    # Backend API MUST ALSO refuse APPROVE with HTTP 400 on all 3!
    for pid in (p_rej.id, p_ins.id, p_nodata.id):
        r = client.post(
            f"/api/ai-research/proposals/{pid}/review",
            json={"action": "APPROVE", "reviewed_by": "operator"},
        )
        assert r.status_code == 400, f"Expected 400 APPROVE_BLOCKED for proposal #{pid}, got {r.status_code}"
        assert "APPROVE_BLOCKED" in str(r.json().get("detail", ""))


