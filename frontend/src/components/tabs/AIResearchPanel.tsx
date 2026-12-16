import React, { useEffect, useState } from "react";
import {
  Play,
  Square,
  StepForward,
  RefreshCw,
  Brain,
  CheckCircle2,
  XCircle,
  Plus,
  Trash2,
  ShieldAlert,
  ShieldCheck,
  BookOpen,
  Grid,
  Sliders,
  ArrowUpCircle,
  Sparkles,
} from "lucide-react";
import { api } from "../../services/api";
import { fmtPf } from "../../utils/format";
import { useToast } from "../Toast";

const ALL_PAIRS = [
  "GOLD#",
  "SILVER#",
  "OILCash#",
  "BRENTCash#",
  "EURUSD#",
  "GBPUSD#",
  "USDJPY#",
  "USDCAD#",
  "AUDUSD#",
  "GBPJPY#",
  "BTCUSD#",
  "ETHUSD#",
  "SOLUSD#",
  "XRPUSD#",
];

const ALL_SETUPS = [
  { id: "liquidity_sweep_fvg_v1", label: "Liquidity Sweep + FVG" },
  { id: "session_breakout_v1", label: "Session Breakout" },
  { id: "ema_pullback_v1", label: "EMA Pullback" },
  { id: "crypto_volatility_squeeze_v1", label: "Volatility Squeeze" },
];

const SESSIONS = ["ALL", "ASIA", "LONDON", "NY", "LONDON_NY_OVERLAP"];

interface AIResearchPanelProps {
  onLifecycleChanged?: () => void;
  /** Render ONLY the LLM Guidance Rules editor (single home: Rules & Learning workspace). */
  rulesOnly?: boolean;
}

export const AIResearchPanel: React.FC<AIResearchPanelProps> = ({ onLifecycleChanged, rulesOnly = false }) => {
  const toast = useToast();
  const [statusData, setStatusData] = useState<any | null>(null);
  const [proposals, setProposals] = useState<any[]>([]);
  const [rules, setRules] = useState<any[]>([]);
  const [inventedSetups, setInventedSetups] = useState<any[]>([]);
  const [decidingSetupId, setDecidingSetupId] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [stepping, setStepping] = useState(false);
  const [savingCfg, setSavingCfg] = useState(false);

  // Editable config state
  const [budget, setBudget] = useState<number>(50);
  const [dailyTokenBudget, setDailyTokenBudget] = useState<number>(100000);
  const [newSetupBudgetPct, setNewSetupBudgetPct] = useState<number>(30);
  const [walletEntries, setWalletEntries] = useState<any[]>([]);
  const [autoTest, setAutoTest] = useState<boolean>(true);
  const [allowCrossAsset, setAllowCrossAsset] = useState<boolean>(false);
  const [backfillingKey, setBackfillingKey] = useState<string | null>(null);
  const [backfillingAll, setBackfillingAll] = useState<boolean>(false);
  const [backfillResults, setBackfillResults] = useState<Record<string, any>>({});
  const [selectedPairs, setSelectedPairs] = useState<string[]>([
    "GOLD#",
    "EURUSD#",
    "GBPUSD#",
    "USDJPY#",
    "BTCUSD#",
  ]);
  const [selectedSetups, setSelectedSetups] = useState<string[]>([
    "liquidity_sweep_fvg_v1",
    "session_breakout_v1",
    "ema_pullback_v1",
    "crypto_volatility_squeeze_v1",
  ]);

  // Sub-panel tabs inside Auto-Research
  const [viewMode, setViewMode] = useState<"HEATMAP" | "SETUPS" | "QUEUE" | "NOTEBOOK" | "WALLET" | "RULES">(
    rulesOnly ? "RULES" : "HEATMAP"
  );

  // Operator Review Queue rejection state
  const [rejectingId, setRejectingId] = useState<number | null>(null);
  const [rejectReason, setRejectReason] = useState<string>("");
  const [rejectAlsoAddDont, setRejectAlsoAddDont] = useState<boolean>(true);
  const [reviewingId, setReviewingId] = useState<number | null>(null);

  // New Operator Rule form + parsed matcher preview + test dry-run state
  const [ruleType, setRuleType] = useState<"DO" | "DONT">("DONT");
  const [ruleText, setRuleText] = useState<string>("");
  const [scopePair, setScopePair] = useState<string>("ALL");
  const [scopeSetup, setScopeSetup] = useState<string>("ALL");
  const [scopeSession, setScopeSession] = useState<string>("ALL");
  const [addingRule, setAddingRule] = useState(false);
  const [parsedPreview, setParsedPreview] = useState<Record<string, any> | null>(null);
  const [ruleTestResult, setRuleTestResult] = useState<any | null>(null);
  const [testingRule, setTestingRule] = useState(false);
  const [sendingDigest, setSendingDigest] = useState(false);
  const [pendingQueue, setPendingQueue] = useState<any[]>([]);

  const fetchAll = async () => {
    setLoading(true);
    if (rulesOnly) {
      try {
        const rl = await api.aiResearch.getRules(false);
        setRules(Array.isArray(rl?.items) ? rl.items : []);
      } catch (e: any) {
        toast.error("LLM Guidance Load Failed", e?.message || String(e));
      } finally {
        setLoading(false);
      }
      return;
    }
    try {
      const [st, pr, pend, rl, invS, wal] = await Promise.all([
        api.aiResearch.getStatus(),
        api.aiResearch.getProposals({ limit: 50 }),
        // Review queue is fetched on its own so it is never truncated by the notebook's 50-row window.
        api.aiResearch.getProposals({ review_status: "PENDING", limit: 200 }).catch(() => ({ items: [] })),
        api.aiResearch.getRules(false),
        api.aiResearch.getSetups().catch(() => ({ items: [] })),
        api.aiResearch.getWallet().catch(() => ({ items: [] })),
      ]);
      setStatusData(st);
      if (st) {
        setBudget(Number(st.daily_trial_budget ?? 50));
        setDailyTokenBudget(Number(st.daily_token_budget ?? 100000));
        setNewSetupBudgetPct(Number(st.new_setup_budget_pct ?? 30));
        setAutoTest(Boolean(st.auto_test_proposals ?? true));
        setAllowCrossAsset(Boolean(st.allow_cross_asset_setups ?? false));
        if (Array.isArray(st.enabled_pairs) && st.enabled_pairs.length > 0) {
          setSelectedPairs(st.enabled_pairs);
        }
        if (Array.isArray(st.enabled_setups) && st.enabled_setups.length > 0) {
          setSelectedSetups(st.enabled_setups);
        }
      }
      setProposals(Array.isArray(pr?.items) ? pr.items : []);
      setPendingQueue(Array.isArray(pend?.items) ? pend.items : []);
      setRules(Array.isArray(rl?.items) ? rl.items : []);
      setInventedSetups(Array.isArray(invS?.items) ? invS.items : []);
      setWalletEntries(Array.isArray(wal?.items) ? wal.items : []);
    } catch (e: any) {
      toast.error("AI Research Load Failed", e?.message || String(e));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchAll();
  }, []);

  const togglePair = (sym: string) => {
    const symU = sym.toUpperCase();
    setSelectedPairs((prev) => {
      const exists = prev.some((p) => p.toUpperCase() === symU);
      if (exists) {
        return prev.length > 1 ? prev.filter((p) => p.toUpperCase() !== symU) : prev;
      }
      return [...prev, sym];
    });
  };

  const toggleSetup = (setupId: string) => {
    setSelectedSetups((prev) =>
      prev.includes(setupId) ? (prev.length > 1 ? prev.filter((s) => s !== setupId) : prev) : [...prev, setupId]
    );
  };

  const handleSaveConfig = async () => {
    setSavingCfg(true);
    try {
      const res = await api.aiResearch.updateConfig({
        daily_trial_budget: budget,
        daily_token_budget: dailyTokenBudget,
        new_setup_budget_pct: newSetupBudgetPct,
        auto_test_proposals: autoTest,
        allow_cross_asset_setups: allowCrossAsset,
        enabled_pairs: selectedPairs,
        enabled_setups: selectedSetups,
      });
      if (res?.state) setStatusData(res.state);
      toast.success(
        "Auto-Research Config Saved",
        `Budget: ${budget}/day (${newSetupBudgetPct}% New / ${100 - newSetupBudgetPct}% Tune) · ${selectedPairs.length} pairs.`
      );
    } catch (e: any) {
      toast.error("Config Save Failed", e?.message || String(e));
    } finally {
      setSavingCfg(false);
    }
  };

  const handleToggleRunning = async () => {
    try {
      if (statusData?.is_running) {
        await api.aiResearch.stop();
        toast.info("Auto-Research Stopped", "Autonomous research loop paused.");
      } else {
        await api.aiResearch.updateConfig({
          daily_trial_budget: budget,
          new_setup_budget_pct: newSetupBudgetPct,
          auto_test_proposals: autoTest,
          allow_cross_asset_setups: allowCrossAsset,
          enabled_pairs: selectedPairs,
          enabled_setups: selectedSetups,
        });
        await api.aiResearch.start();
        toast.success("Auto-Research Started", "Autonomous research loop running on Phase 4 Factory.");
      }
      await fetchAll();
    } catch (e: any) {
      toast.error("Toggle Failed", e?.message || String(e));
    }
  };

  const handleStepOnce = async (autoExec: boolean, cycleMode: "AUTO" | "NEW_SETUP" | "TUNE" = "AUTO") => {
    setStepping(true);
    try {
      const res = await api.aiResearch.step({ auto_execute: autoExec, cycle_mode: cycleMode });
      toast.success(
        `Research Step (${res?.cycle_mode || cycleMode}): ${res?.status || "DONE"}`,
        res?.reason || res?.selection_reason || `Proposal #${res?.proposal_id ?? "?"} processed.`
      );
      await fetchAll();
      if (onLifecycleChanged) onLifecycleChanged();
    } catch (e: any) {
      toast.error("Research Step Failed", e?.message || String(e));
    } finally {
      setStepping(false);
    }
  };

  const handleDecideSetup = async (setup: any, action: "KEEP" | "BAN") => {
    setDecidingSetupId(setup.id);
    try {
      const res = await api.aiResearch.decideSetup(setup.id, {
        action,
        reason: action === "BAN" ? `Banned by operator from AI Setups tab (${setup.name})` : undefined,
        decided_by: "operator",
      });
      if (action === "BAN") {
        toast.info(
          `Setup Family Banned`,
          `${setup.name} banned and converted into active DONT rule #${res?.operator_rule?.id ?? "?"}.`
        );
      } else {
        toast.success(`Setup Family Kept`, `${setup.name} marked KEPT and added to the 70% tuning pool.`);
      }
      await fetchAll();
    } catch (e: any) {
      toast.error("Setup Decision Failed", e?.message || String(e));
    } finally {
      setDecidingSetupId(null);
    }
  };

  const handleSendComboIdToShadow = async (combinationId: number, label: string) => {
    try {
      await api.factory.promote(combinationId, {
        target_status: "SHADOW",
        approved_by: "operator",
        manual_approval: true,
        reason: `AI-invented setup ${label} sent to SHADOW by operator`,
      });
      toast.success("Sent to SHADOW", `Combination #${combinationId} moved to SHADOW (signal-only; zero auto-LIVE).`);
      await fetchAll();
      if (onLifecycleChanged) onLifecycleChanged();
    } catch (e: any) {
      toast.error("Send to SHADOW Failed", e?.message || String(e));
    }
  };

  const handleApproveProposal = async (prop: any) => {
    setReviewingId(prop.id);
    try {
      const res = await api.aiResearch.reviewProposal(prop.id, {
        action: "APPROVE",
        reviewed_by: "operator",
      });
      toast.success("Proposal Approved", `Proposal #${prop.id} approved${res?.execution ? " & evaluated in Strategy Factory" : ""}.`);
      await fetchAll();
      if (onLifecycleChanged) onLifecycleChanged();
    } catch (e: any) {
      toast.error("Approve Failed", e?.message || String(e));
    } finally {
      setReviewingId(null);
    }
  };

  const handleConfirmRejectProposal = async (prop: any) => {
    const cleanReason = rejectReason.trim() || "Rejected by operator";
    setReviewingId(prop.id);
    try {
      await api.aiResearch.reviewProposal(prop.id, {
        action: "REJECT",
        reason: cleanReason,
        reviewed_by: "operator",
        add_rule: rejectAlsoAddDont
          ? {
              rule_type: "DONT",
              rule_text: cleanReason,
              scope_pair: prop.symbol || "ALL",
              scope_setup: prop.setup_type || "ALL",
              scope_session: prop.spec?.session_window || "ALL",
            }
          : undefined,
      });
      toast.info("Proposal Rejected", `Feedback saved for next AI generation prompt${rejectAlsoAddDont ? " + DONT rule added" : ""}.`);
      setRejectingId(null);
      setRejectReason("");
      await fetchAll();
    } catch (e: any) {
      toast.error("Reject Failed", e?.message || String(e));
    } finally {
      setReviewingId(null);
    }
  };

  const handleSendCombinationToShadow = async (prop: any) => {
    if (!prop.combination_id) return;
    try {
      await api.factory.promote(prop.combination_id, {
        target_status: "SHADOW",
        approved_by: "operator",
        manual_approval: true,
        reason: `Promoted from AI Strategy Lab Proposal #${prop.id}`,
      });
      toast.success("Sent to SHADOW", `Combination #${prop.combination_id} entered signal-only SHADOW via PromotionManager.`);
      await fetchAll();
      if (onLifecycleChanged) onLifecycleChanged();
    } catch (e: any) {
      toast.error("Send to SHADOW Blocked", e?.message || String(e));
    }
  };

  const handlePreviewRule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ruleText.trim()) return;
    setAddingRule(true);
    setRuleTestResult(null);
    try {
      const res = await api.aiResearch.previewRule({
        rule_type: ruleType,
        rule_text: ruleText.trim(),
        scope_pair: scopePair,
        scope_setup: scopeSetup,
        scope_session: scopeSession,
      });
      setParsedPreview(res?.parsed_matcher || null);
    } catch (err: any) {
      toast.error("Rule Parse Failed", err?.message || String(err));
    } finally {
      setAddingRule(false);
    }
  };

  const handleTestDraftRule = async () => {
    if (!ruleText.trim()) return;
    setTestingRule(true);
    try {
      const res = await api.aiResearch.testRule({
        rule_type: ruleType,
        rule_text: ruleText.trim(),
        scope_pair: scopePair,
        scope_setup: scopeSetup,
        scope_session: scopeSession,
      });
      setParsedPreview(res?.parsed_matcher || parsedPreview);
      setRuleTestResult({ label: "Draft Rule", ...res });
    } catch (err: any) {
      toast.error("Test Rule Failed", err?.message || String(err));
    } finally {
      setTestingRule(false);
    }
  };

  const handleTestSavedRule = async (r: any) => {
    setTestingRule(true);
    try {
      const res = await api.aiResearch.testRule({ rule_id: r.id });
      setRuleTestResult({ label: `Rule #${r.id}`, ...res });
    } catch (err: any) {
      toast.error("Test Rule Failed", err?.message || String(err));
    } finally {
      setTestingRule(false);
    }
  };

  const handleConfirmAndActivateNewRule = async () => {
    if (!ruleText.trim() || !parsedPreview) return;
    setAddingRule(true);
    try {
      await api.aiResearch.createRule({
        rule_type: ruleType,
        rule_text: ruleText.trim(),
        scope_pair: scopePair,
        scope_setup: scopeSetup,
        scope_session: scopeSession,
        matcher: parsedPreview,
        active: true,
        confirmed: true,
      });
      setRuleText("");
      setParsedPreview(null);
      setRuleTestResult(null);
      toast.success("Rule Confirmed & Activated", `${ruleType} rule verified and active for future AI proposals.`);
      await fetchAll();
    } catch (err: any) {
      toast.error("Rule Activation Failed", err?.message || String(err));
    } finally {
      setAddingRule(false);
    }
  };

  const handleConfirmSavedRule = async (r: any) => {
    try {
      await api.aiResearch.confirmRule(r.id, { confirmed_by: "operator" });
      toast.success("Rule Confirmed", `Operator rule #${r.id} is now active.`);
      await fetchAll();
    } catch (err: any) {
      toast.error("Confirm Failed", err?.message || String(err));
    }
  };

  const handleBackfillNow = async (symbol: string, timeframe: string) => {
    const key = `${symbol}__${timeframe}`;
    setBackfillingKey(key);
    try {
      const res = await api.data.backfill({ symbol, timeframes: [timeframe], years: 3.0 });
      const tfRes = res?.timeframes?.[timeframe] || res?.results?.[timeframe] || res;
      setBackfillResults((prev) => ({ ...prev, [key]: tfRes }));
      const bars = tfRes?.bars_stored ?? tfRes?.bars_saved ?? tfRes?.bars_fetched ?? tfRes?.bars ?? 0;
      const days = tfRes?.coverage_days != null ? `${Number(tfRes.coverage_days).toFixed(0)}d` : "";
      const earliest = (tfRes?.actual_earliest_utc || tfRes?.earliest_bar_utc || tfRes?.start_utc || "n/a").slice(0, 10);
      const latest = (tfRes?.actual_latest_utc || tfRes?.latest_bar_utc || tfRes?.end_utc || "n/a").slice(0, 10);
      const dqPassed = tfRes?.quality_passed ?? tfRes?.data_quality?.passed;
      toast.success(
        `Backfill Complete: ${symbol} ${timeframe}`,
        `${bars.toLocaleString()} bars (${days}, ${earliest} → ${latest})${dqPassed !== undefined ? ` · Quality: ${dqPassed ? "PASS" : "FAIL"}` : ""}`
      );
      await fetchAll();
    } catch (err: any) {
      setBackfillResults((prev) => ({ ...prev, [key]: { error: err?.message || String(err) } }));
      toast.error(`Backfill Failed (${symbol} ${timeframe})`, err?.message || String(err));
    } finally {
      setBackfillingKey(null);
    }
  };

  const handleBackfillAllSelected = async () => {
    if (backfillingAll || selectedPairs.length === 0) return;
    setBackfillingAll(true);
    let okCount = 0;
    try {
      for (const sym of selectedPairs) {
        const res = await api.data.backfill({ symbol: sym, timeframes: ["M15", "H1", "H4"], years: 3.0 });
        const tfs = res?.timeframes || {};
        for (const tf of Object.keys(tfs)) {
          setBackfillResults((prev) => ({ ...prev, [`${sym}__${tf}`]: tfs[tf] }));
        }
        okCount += 1;
      }
      toast.success(
        "3-Year Backfill Complete",
        `Backfilled M15/H1/H4 history for ${okCount}/${selectedPairs.length} selected pair(s).`
      );
      await fetchAll();
    } catch (err: any) {
      toast.error("Backfill All Failed", err?.message || String(err));
    } finally {
      setBackfillingAll(false);
    }
  };

  const handleSendDailyDigest = async () => {
    setSendingDigest(true);
    try {
      const res = await api.aiResearch.sendDailyDigest(false);
      if (res?.sent) {
        toast.success("Daily Digest Sent", `Sent ${res.date_utc} UTC AI Strategy Lab digest to Telegram.`);
      } else if (res?.skipped_reason === "ALREADY_SENT_TODAY") {
        toast.info("Already Sent Today", `Digest for ${res.date_utc} UTC was already delivered (1/day cap).`);
      } else {
        toast.warning("Digest Previewed", "Telegram not configured or delivery returned false.");
      }
      await fetchAll();
    } catch (err: any) {
      toast.error("Digest Failed", err?.message || String(err));
    } finally {
      setSendingDigest(false);
    }
  };

  const handleToggleRule = async (r: any) => {
    try {
      await api.aiResearch.updateRule(r.id, { active: !r.active });
      await fetchAll();
    } catch (err: any) {
      toast.error("Rule Update Failed", err?.message || String(err));
    }
  };

  const handleDeleteRule = async (id: number) => {
    try {
      await api.aiResearch.deleteRule(id);
      toast.info("Rule Deleted", `LLM guidance rule #${id} removed.`);
      await fetchAll();
    } catch (err: any) {
      toast.error("Rule Delete Failed", err?.message || String(err));
    }
  };

  const handleBulkRuleAction = async (action: "ACTIVATE_CONFIRMED" | "DELETE_INACTIVE") => {
    try {
      const res = await api.aiResearch.bulkRuleAction(action);
      toast.success(
        action === "ACTIVATE_CONFIRMED" ? "LLM Guidance Activated" : "Inactive Rules Removed",
        `Updated ${res?.affected_count ?? 0} LLM guidance rule(s).`
      );
      await fetchAll();
    } catch (err: any) {
      toast.error("Bulk Rule Action Failed", err?.message || String(err));
    }
  };

  const handleExpireStaleQueue = async () => {
    try {
      const res = await api.aiResearch.expireStaleProposals();
      toast.info(
        "Review Queue Cleaned",
        `Auto-expired ${res?.expired_count ?? 0} rejected/insufficient-data proposal(s).`
      );
      await fetchAll();
    } catch (err: any) {
      toast.error("Queue Cleanup Failed", err?.message || String(err));
    }
  };

  // Build lookup for pair x setup heatmap
  const heatmapMap: Record<string, any> = {};
  (statusData?.heatmap || []).forEach((cell: any) => {
    heatmapMap[`${cell.symbol}__${cell.setup_type}`] = cell;
  });

  const heatmapPairs: string[] = statusData?.enabled_pairs || selectedPairs;
  const heatmapSetups: string[] = statusData?.enabled_setups || selectedSetups;

  const cellColor = (cell: any) => {
    if (!cell || cell.trials === 0) return "bg-slate-900/80 border-slate-800 text-slate-500";
    if (cell.insufficient_evidence || cell.best_expectancy_r === null || cell.best_expectancy_r === undefined) {
      return "bg-amber-950/30 border-amber-800/50 text-amber-300";
    }
    const exp = Number(cell.best_expectancy_r);
    if (exp >= 0.25) return "bg-emerald-950/70 border-emerald-500/50 text-emerald-300";
    if (exp > 0) return "bg-emerald-950/35 border-emerald-700/40 text-emerald-400";
    return "bg-rose-950/40 border-rose-800/40 text-rose-300";
  };

  const pendingProposals = pendingQueue.filter((p) => p.operator_review_status === "PENDING" && ["PROPOSED", "TESTED"].includes(p.status));

  return (
    <div className="bg-[#121824] border border-slate-800 rounded-xl p-4 flex flex-col space-y-3">
      {!rulesOnly && (<>
      {/* Header & Controls */}
      <div className="border-b border-slate-800 pb-2.5 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Brain className="w-5 h-5 text-cyan-400" />
          <div>
            <div className="font-bold text-white text-sm flex items-center gap-2">
              <span>AI STRATEGY LAB — AUTO-RESEARCH</span>
              <span
                className={`px-1.5 py-0.5 rounded text-[9px] font-mono font-bold border ${
                  statusData?.is_running
                    ? "bg-emerald-950/70 border-emerald-600/60 text-emerald-300"
                    : "bg-slate-900 border-slate-700 text-slate-400"
                }`}
              >
                {statusData?.is_running ? "RUNNING" : "STOPPED"}
              </span>
            </div>
            <div className="text-[10px] text-slate-400 font-mono">
              Phase 4 Factory · 3y Real Data · WF + Holdout Lock · Max AI Stage: BACKTEST_PASSED (Zero Auto-LIVE)
            </div>
          </div>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            onClick={handleToggleRunning}
            className={`px-2.5 py-1 rounded-lg text-[11px] font-bold flex items-center gap-1 transition ${
              statusData?.is_running
                ? "bg-rose-600 hover:bg-rose-500 text-white"
                : "bg-emerald-600 hover:bg-emerald-500 text-white"
            }`}
          >
            {statusData?.is_running ? <Square className="w-3 h-3" /> : <Play className="w-3 h-3" />}
            <span>{statusData?.is_running ? "Stop Loop" : "Start Loop"}</span>
          </button>
          <button
            onClick={() => handleStepOnce(autoTest, "AUTO")}
            disabled={stepping}
            className="px-2.5 py-1 rounded-lg bg-cyan-600 hover:bg-cyan-500 text-slate-950 text-[11px] font-bold flex items-center gap-1 disabled:opacity-50"
            title="Run 1 autonomous research cycle immediately (respects New/Tune budget split)"
          >
            <StepForward className="w-3 h-3" />
            <span>{stepping ? "Running..." : autoTest ? "Run 1 Trial" : "Propose 1"}</span>
          </button>
          <button
            onClick={() => handleStepOnce(autoTest, "NEW_SETUP")}
            disabled={stepping}
            className="px-2 py-1 rounded-lg bg-fuchsia-950/80 hover:bg-fuchsia-900 border border-fuchsia-700/60 text-fuchsia-200 text-[10px] font-bold flex items-center gap-1 disabled:opacity-50"
            title="Ask Gemini to invent 1 NEW Building-Block DSL setup family (zero free code, no-lookahead verified)"
          >
            <Sparkles className="w-3 h-3" />
            <span>Invent 1</span>
          </button>
          <button
            onClick={handleBackfillAllSelected}
            disabled={backfillingAll}
            className="px-2 py-1 rounded-lg bg-indigo-950/80 hover:bg-indigo-900 border border-indigo-700/60 text-indigo-200 text-[10px] font-bold disabled:opacity-50"
            title="Download 3 years of real MT5 M15/H1/H4 Parquet history for all selected pairs"
          >
            {backfillingAll ? "Backfilling..." : "Backfill 3y"}
          </button>
          <button
            onClick={handleSendDailyDigest}
            disabled={sendingDigest}
            className="px-2 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 text-[10px] font-bold disabled:opacity-50"
            title={`Send once-daily Telegram digest (last sent: ${statusData?.last_digest_sent_date_utc || "never"})`}
          >
            {sendingDigest ? "Sending..." : "Digest"}
          </button>
          <button
            onClick={fetchAll}
            disabled={loading}
            className="p-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300"
            title="Refresh Auto-Research State"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      {/* Single-Flight Lock & DQ-Blocked Pairs Banners */}
      {statusData?.single_flight_lock?.locked && (
        <div className="px-2.5 py-1.5 rounded-lg bg-cyan-950/50 border border-cyan-700/60 text-cyan-200 font-mono text-[10px] flex items-center justify-between gap-2">
          <span>
            Single-Flight Trial Lock Active ({statusData.single_flight_lock.owner}) · elapsed{" "}
            {statusData.single_flight_lock.age_sec}s / {statusData.single_flight_lock.stale_timeout_sec}s stale limit.
          </span>
          <span className="text-[9px] text-cyan-300">Concurrent trials blocked</span>
        </div>
      )}
      {statusData?.dq_blocked_pairs && Object.keys(statusData.dq_blocked_pairs).length > 0 && (
        <div className="px-2.5 py-1.5 rounded-lg bg-rose-950/50 border border-rose-700/60 text-rose-200 font-mono text-[10px] space-y-0.5">
          <div className="font-bold">
            DQ-Blocked Pairs ({Object.keys(statusData.dq_blocked_pairs).length}) — excluded until DataQualityReport passes:
          </div>
          {Object.entries(statusData.dq_blocked_pairs).map(([sym, info]: [string, any]) => (
            <div key={sym} className="text-[9px] text-rose-300">
              • <b>{sym}</b>: {info?.reason || "DataQualityReport failed"}
            </div>
          ))}
        </div>
      )}

      {/* LLM Backoff Banner (when active) */}
      {statusData?.llm_backoff?.backoff_until_utc && (
        <div className="px-2.5 py-1.5 rounded-lg bg-amber-950/50 border border-amber-700/60 text-amber-200 font-mono text-[10px] flex items-center justify-between gap-2">
          <span>
            LLM Backoff Active ({statusData.llm_backoff.consecutive_failures} failure(s)) until{" "}
            {statusData.llm_backoff.backoff_until_utc} — 0 trials consumed.
          </span>
          <span className="truncate max-w-[220px] opacity-80">{statusData.llm_backoff.last_error}</span>
        </div>
      )}

      {/* Budget, Trial, LLM Error Budget & Daily LLM Cost Strip */}
      <div className="grid grid-cols-2 md:grid-cols-6 gap-2 font-mono text-[11px]">
        <div className="bg-slate-950/70 border border-slate-800/80 rounded-lg p-2">
          <div className="text-[9px] text-slate-500 uppercase">Daily Budget (UTC)</div>
          <div className="font-bold text-cyan-300">
            {statusData?.daily_trials_used ?? 0} / {statusData?.daily_trial_budget ?? budget}
          </div>
        </div>
        <div className="bg-slate-950/70 border border-slate-800/80 rounded-lg p-2">
          <div className="text-[9px] text-slate-500 uppercase">Global Factory Trials</div>
          <div className="font-bold text-white">{statusData?.global_trials_total ?? 0}</div>
        </div>
        <div className="bg-slate-950/70 border border-slate-800/80 rounded-lg p-2">
          <div className="text-[9px] text-slate-500 uppercase">Review Queue</div>
          <div className="font-bold text-amber-300">{statusData?.pending_review_count ?? pendingProposals.length} pending</div>
        </div>
        <div
          className="bg-slate-950/70 border border-slate-800/80 rounded-lg p-2"
          title="LLM Guidance Rules (operator_rules) fed to the generator vs Live Gate Rules (learned_pair_rules)"
        >
          <div className="text-[9px] text-slate-500 uppercase">LLM Guidance Rules</div>
          <div className="font-bold text-emerald-300">
            {statusData?.active_rules_count ?? rules.filter((r) => r.active).length} /{" "}
            {statusData?.total_operator_rules_count ?? rules.length}
          </div>
          {typeof statusData?.live_gate_rules_count === "number" && (
            <div className="text-[8px] text-slate-400">Live Gates: {statusData.live_gate_rules_count} LIVE</div>
          )}
        </div>
        <div
          className="bg-slate-950/70 border border-slate-800/80 rounded-lg p-2"
          title={
            statusData?.llm_error_stats?.error_breakdown
              ? JSON.stringify(statusData.llm_error_stats.error_breakdown)
              : "No LLM errors today"
          }
        >
          <div className="text-[9px] text-slate-500 uppercase">LLM Errors Today</div>
          <div
            className={`font-bold ${
              (statusData?.llm_error_stats?.errors_today ?? 0) > 0 ? "text-rose-400" : "text-emerald-400"
            }`}
          >
            {statusData?.llm_error_stats?.errors_today ?? 0} / {statusData?.llm_error_stats?.daily_error_budget ?? 15}
          </div>
          {statusData?.llm_error_stats?.error_breakdown &&
            Object.keys(statusData.llm_error_stats.error_breakdown).length > 0 && (
              <div className="text-[8px] text-rose-300/80 truncate">
                {Object.entries(statusData.llm_error_stats.error_breakdown)
                  .slice(0, 2)
                  .map(([k, v]) => `${k.replace("LLM_", "")}:${v}`)
                  .join(" · ")}
              </div>
            )}
        </div>
        <div
          className="bg-slate-950/70 border border-slate-800/80 rounded-lg p-2"
          title={`Fast: ${statusData?.llm_usage?.llm_fast_model || "gemini-3.5-flash-lite"} | Reasoning: ${statusData?.llm_usage?.llm_reasoning_model || "gemini-3.6-flash"}`}
        >
          <div className="text-[9px] text-slate-500 uppercase">LLM Today</div>
          <div className="font-bold text-indigo-300">
            {(statusData?.llm_usage?.total_tokens ?? 0).toLocaleString()}t · $
            {Number(statusData?.llm_usage?.estimated_cost_usd ?? 0).toFixed(4)}
          </div>
        </div>
      </div>

      {/* Compact Config Controls: Budget, Pairs, Setups */}
      <div className="bg-slate-950/60 border border-slate-800/80 rounded-lg p-2.5 space-y-2 text-[11px]">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-mono">
            <Sliders className="w-3.5 h-3.5 text-slate-400" />
            <label className="text-slate-400">Daily Budget:</label>
            <input
              type="number"
              min={1}
              max={500}
              value={budget}
              onChange={(e) => setBudget(Math.max(1, Math.min(500, parseInt(e.target.value, 10) || 50)))}
              className="w-16 bg-slate-900 border border-slate-700 rounded px-1.5 py-0.5 text-white font-bold"
            />
            <label className="text-slate-400 ml-2" title="Daily Gemini token cap (UTC)">
              Token Cap:
            </label>
            <input
              type="number"
              min={1000}
              max={5000000}
              step={5000}
              value={dailyTokenBudget}
              onChange={(e) =>
                setDailyTokenBudget(Math.max(1000, Math.min(5000000, parseInt(e.target.value, 10) || 100000)))
              }
              className="w-24 bg-slate-900 border border-indigo-800/70 rounded px-1.5 py-0.5 text-indigo-200 font-bold"
            />
            <label
              className="text-slate-400 ml-2"
              title="Percentage of cycles dedicated to inventing NEW Building-Block DSL setups vs tuning existing ones"
            >
              New Setup %:
            </label>
            <input
              type="number"
              min={0}
              max={100}
              value={newSetupBudgetPct}
              onChange={(e) =>
                setNewSetupBudgetPct(Math.max(0, Math.min(100, parseInt(e.target.value, 10) || 0)))
              }
              className="w-14 bg-slate-900 border border-fuchsia-800/70 rounded px-1.5 py-0.5 text-fuchsia-200 font-bold"
            />
            <span className="text-[9px] text-slate-500">
              ({newSetupBudgetPct}% New / {100 - newSetupBudgetPct}% Tune)
            </span>
            <label className="flex items-center gap-1 text-slate-300 cursor-pointer ml-2">
              <input
                type="checkbox"
                checked={autoTest}
                onChange={(e) => setAutoTest(e.target.checked)}
                className="rounded bg-slate-900 border-slate-700"
              />
              <span>Auto-Run Factory</span>
            </label>
            <label
              className="flex items-center gap-1 text-slate-300 cursor-pointer ml-2"
              title="Allow cross-asset setups (e.g. crypto_* on FX/Metals). Off by default."
            >
              <input
                type="checkbox"
                checked={allowCrossAsset}
                onChange={(e) => setAllowCrossAsset(e.target.checked)}
                className="rounded bg-slate-900 border-slate-700"
              />
              <span>Cross-Asset Setups</span>
            </label>
          </div>
          <button
            onClick={handleSaveConfig}
            disabled={savingCfg}
            className="px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-cyan-300 font-bold text-[10px] border border-slate-700"
          >
            {savingCfg ? "Saving..." : "Save Scope"}
          </button>
        </div>

        {/* Pairs Selector */}
        <div className="flex flex-wrap items-center gap-1">
          <span className="text-[10px] text-slate-500 font-mono mr-1">PAIRS:</span>
          {ALL_PAIRS.map((sym) => {
            const active = selectedPairs.some((p) => p.toUpperCase() === sym.toUpperCase());
            return (
              <button
                key={sym}
                onClick={() => togglePair(sym)}
                className={`px-1.5 py-0.5 rounded font-mono text-[10px] border transition ${
                  active
                    ? "bg-cyan-950/70 border-cyan-600/60 text-cyan-200 font-bold"
                    : "bg-slate-900 border-slate-800 text-slate-500 hover:text-slate-300"
                }`}
              >
                {sym}
              </button>
            );
          })}
        </div>

        {/* Setups Selector */}
        <div className="flex flex-wrap items-center gap-1">
          <span className="text-[10px] text-slate-500 font-mono mr-1">SETUPS:</span>
          {ALL_SETUPS.map((s) => {
            const active = selectedSetups.includes(s.id);
            return (
              <button
                key={s.id}
                onClick={() => toggleSetup(s.id)}
                className={`px-1.5 py-0.5 rounded font-mono text-[10px] border transition ${
                  active
                    ? "bg-indigo-950/70 border-indigo-500/60 text-indigo-200 font-bold"
                    : "bg-slate-900 border-slate-800 text-slate-500 hover:text-slate-300"
                }`}
              >
                {s.label}
              </button>
            );
          })}
        </div>
      </div>

      {/* Sub-navigation: Heatmap | Review Queue | AI Notebook | Operator Rules */}
      <div className="flex items-center gap-1 bg-slate-950/80 p-1 rounded-lg border border-slate-800 text-[11px] font-bold">
        <button
          onClick={() => setViewMode("HEATMAP")}
          className={`flex-1 py-1 px-2 rounded flex items-center justify-center gap-1 ${
            viewMode === "HEATMAP" ? "bg-cyan-600 text-slate-950" : "text-slate-400 hover:text-white"
          }`}
        >
          <Grid className="w-3 h-3" />
          <span>Heatmap</span>
        </button>
        <button
          onClick={() => setViewMode("SETUPS")}
          className={`flex-1 py-1 px-2 rounded flex items-center justify-center gap-1 ${
            viewMode === "SETUPS" ? "bg-fuchsia-600 text-white" : "text-slate-400 hover:text-white"
          }`}
        >
          <Sparkles className="w-3 h-3" />
          <span>Setups ({inventedSetups.length})</span>
        </button>
        <button
          onClick={() => setViewMode("QUEUE")}
          className={`flex-1 py-1 px-2 rounded flex items-center justify-center gap-1 ${
            viewMode === "QUEUE" ? "bg-amber-600 text-slate-950" : "text-slate-400 hover:text-white"
          }`}
        >
          <CheckCircle2 className="w-3 h-3" />
          <span>Review ({pendingProposals.length})</span>
        </button>
        <button
          onClick={() => setViewMode("NOTEBOOK")}
          className={`flex-1 py-1 px-2 rounded flex items-center justify-center gap-1 ${
            viewMode === "NOTEBOOK" ? "bg-indigo-600 text-white" : "text-slate-400 hover:text-white"
          }`}
        >
          <BookOpen className="w-3 h-3" />
          <span>Notebook ({proposals.length})</span>
        </button>
        <button
          onClick={() => setViewMode("WALLET")}
          className={`flex-1 py-1 px-2 rounded flex items-center justify-center gap-1 ${
            viewMode === "WALLET" ? "bg-emerald-600 text-slate-950" : "text-slate-400 hover:text-white"
          }`}
        >
          <ShieldCheck className="w-3 h-3" />
          <span>Wallet ({walletEntries.length})</span>
        </button>
      </div>
      </>)}

      {/* VIEW: STRATEGY WALLET (DEMO auto-enabled at min lot; LIVE strictly manual) */}
      {viewMode === "WALLET" && (
        <div className="space-y-2 max-h-[380px] overflow-y-auto pr-1">
          <div className="flex items-center justify-between text-[10px] font-mono text-slate-400 bg-slate-950/70 border border-slate-800 rounded px-2.5 py-1.5">
            <span>
              PASS strategies auto-enable on <b className="text-emerald-300">DEMO (min lot)</b>. Auto-retire after 20 DEMO trades if Exp &lt; 0. <b className="text-amber-300">LIVE stays manual.</b>
            </span>
            <button
              onClick={async () => {
                try {
                  const res = await api.aiResearch.evaluateWallet();
                  toast.info("Wallet Evaluated", `Checked ${res.checked}, auto-retired ${res.retired_count}.`);
                  await fetchAll();
                } catch (e: any) {
                  toast.error("Wallet Eval Failed", e?.message || String(e));
                }
              }}
              className="px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 border border-slate-700 text-cyan-300 font-bold"
            >
              Check 20-Trade Retire
            </button>
          </div>
          {walletEntries.length === 0 ? (
            <div className="text-center text-slate-500 text-xs py-6">
              Strategy Wallet is empty. Passing Auto-Research trials appear here automatically on DEMO (min lot).
            </div>
          ) : (
            <div className="overflow-x-auto bg-slate-950/75 border border-slate-800 rounded-lg">
              <table className="w-full text-left font-mono text-[10px]">
                <thead>
                  <tr className="text-slate-500 border-b border-slate-800">
                    <th className="py-1.5 px-2">Strategy</th>
                    <th className="py-1.5 px-2">Pair / TF</th>
                    <th className="py-1.5 px-2">BT PF / Exp / DD</th>
                    <th className="py-1.5 px-2">DEMO Trades / Exp</th>
                    <th className="py-1.5 px-2">Status</th>
                    <th className="py-1.5 px-2 text-right">Controls</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60">
                  {walletEntries.map((w: any) => (
                    <tr key={w.id}>
                      <td className="py-1.5 px-2 font-bold text-slate-100">
                        {w.name}
                        <div className="text-[8px] text-slate-500">{w.dsl_hash?.slice(0, 10)} · min-lot</div>
                      </td>
                      <td className="py-1.5 px-2 text-cyan-300">
                        {w.symbol} {w.timeframe}
                      </td>
                      <td className="py-1.5 px-2">
                        PF {Number(w.backtest_pf || 0).toFixed(2)} · {Number(w.backtest_expectancy_r || 0) >= 0 ? "+" : ""}
                        {Number(w.backtest_expectancy_r || 0).toFixed(2)}R · DD {Number(w.backtest_max_dd_pct || 0).toFixed(1)}% ({w.backtest_trades}t)
                      </td>
                      <td className="py-1.5 px-2">
                        {w.demo_trades}t · {Number(w.demo_expectancy_r || 0) >= 0 ? "+" : ""}
                        {Number(w.demo_expectancy_r || 0).toFixed(3)}R
                      </td>
                      <td className="py-1.5 px-2">
                        <span
                          className={`px-1.5 py-0.5 rounded text-[9px] font-bold ${
                            w.status === "DEMO_ACTIVE"
                              ? "bg-emerald-950/80 text-emerald-300 border border-emerald-700/60"
                              : w.status === "RETIRED"
                              ? "bg-rose-950/80 text-rose-300 border border-rose-700/60"
                              : "bg-slate-800 text-slate-300"
                          }`}
                        >
                          {w.status}
                        </span>
                        <span className="ml-1 text-[8px] text-amber-300">LIVE:MANUAL</span>
                        {w.retire_reason && <div className="text-[8px] text-rose-300 truncate max-w-[160px]">{w.retire_reason}</div>}
                      </td>
                      <td className="py-1.5 px-2 text-right space-x-1">
                        {w.status !== "RETIRED" && (
                          <>
                            <button
                              onClick={async () => {
                                await api.aiResearch.toggleWallet(w.id);
                                await fetchAll();
                              }}
                              className="px-1.5 py-0.5 rounded bg-slate-800 hover:bg-slate-700 border border-slate-700 text-cyan-200 text-[9px]"
                            >
                              {w.demo_enabled ? "Pause DEMO" : "Enable DEMO"}
                            </button>
                            <button
                              onClick={async () => {
                                await api.aiResearch.retireWallet(w.id);
                                await fetchAll();
                              }}
                              className="px-1.5 py-0.5 rounded bg-rose-950/70 hover:bg-rose-900 border border-rose-700/60 text-rose-200 text-[9px]"
                            >
                              Retire
                            </button>
                          </>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* VIEW 1B: AI-Invented Setup Families (Building-Block DSL, Keep / Ban -> DONT Rule) */}
      {viewMode === "SETUPS" && (
        <div className="space-y-2 max-h-[380px] overflow-y-auto pr-1">
          {inventedSetups.length === 0 ? (
            <div className="text-center text-slate-500 text-xs py-6">
              No AI-invented setup families yet. Click &quot;Invent 1&quot; or start the loop (default 30% New Setups / 70% Tuning).
            </div>
          ) : (
            inventedSetups.map((s) => (
              <div
                key={s.id}
                className="bg-slate-950/75 border border-slate-800 rounded-lg p-2.5 space-y-2 text-[11px]"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 flex-wrap font-mono">
                    <span className="font-bold text-white">{s.name}</span>
                    <span className="text-[9px] text-slate-400">({s.family_id})</span>
                    <span className="px-1.5 py-0.5 rounded text-[8px] font-bold bg-fuchsia-950/70 border border-fuchsia-700/60 text-fuchsia-200">
                      source={s.source || "LLM_NEW_SETUP"}
                    </span>
                    <span className="px-1.5 py-0.5 rounded text-[8px] font-bold bg-slate-900 border border-indigo-800/60 text-indigo-200">
                      model={s.llm_model}
                    </span>
                    <span
                      className={`px-1.5 py-0.5 rounded text-[8px] font-bold border ${
                        s.status === "KEPT"
                          ? "bg-emerald-950/70 border-emerald-700/60 text-emerald-300"
                          : s.status === "BANNED"
                          ? "bg-rose-950/70 border-rose-700/60 text-rose-300"
                          : "bg-slate-900 border-slate-700 text-slate-300"
                      }`}
                    >
                      {s.status}
                    </span>
                  </div>
                  <div className="flex items-center gap-1.5">
                    {s.status !== "KEPT" && (
                      <button
                        onClick={() => handleDecideSetup(s, "KEEP")}
                        disabled={decidingSetupId === s.id}
                        className="px-2 py-0.5 rounded bg-emerald-950/80 hover:bg-emerald-900 border border-emerald-700/60 text-emerald-300 text-[10px] font-bold disabled:opacity-50"
                      >
                        Keep
                      </button>
                    )}
                    {s.status !== "BANNED" && (
                      <button
                        onClick={() => handleDecideSetup(s, "BAN")}
                        disabled={decidingSetupId === s.id}
                        className="px-2 py-0.5 rounded bg-rose-950/80 hover:bg-rose-900 border border-rose-700/60 text-rose-300 text-[10px] font-bold disabled:opacity-50"
                        title="Ban this family and create an active DONT rule so future cycles never repeat it"
                      >
                        Ban (+ DONT)
                      </button>
                    )}
                  </div>
                </div>

                <div className="bg-slate-900/70 border border-slate-800/80 rounded p-2 text-[10px] text-slate-200 leading-relaxed">
                  <span className="text-fuchsia-300 font-bold font-mono mr-1">LOGIC:</span>
                  {s.plain_english_logic}
                </div>

                {s.ban_reason && (
                  <div className="text-[10px] text-rose-300 font-mono">
                    BANNED (Rule #{s.operator_rule_id ?? "?"}): {s.ban_reason}
                  </div>
                )}

                {Array.isArray(s.per_pair_stats) && s.per_pair_stats.length > 0 ? (
                  <div className="overflow-x-auto">
                    <table className="w-full text-left font-mono text-[10px]">
                      <thead>
                        <tr className="text-slate-500 border-b border-slate-800">
                          <th className="py-1 pr-2">Pair</th>
                          <th className="py-1 px-2">Trades</th>
                          <th className="py-1 px-2">PF</th>
                          <th className="py-1 px-2">Expectancy</th>
                          <th className="py-1 px-2">Stage</th>
                          <th className="py-1 pl-2 text-right">Action</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-800/50">
                        {s.per_pair_stats.map((ps: any) => (
                          <tr key={`${s.id}-${ps.symbol}`}>
                            <td className="py-1 pr-2 font-bold text-slate-100">{ps.symbol}</td>
                            <td
                              className="py-1 px-2"
                              title={`In-sample: ${ps.is_trades ?? "-"} trades · Walk-forward OOS: ${ps.oos_trades ?? "-"} trades. PF/expectancy shown are from ${ps.metrics_window === "WF_OOS" ? "walk-forward OOS" : "in-sample"}.`}
                            >
                              {ps.trades}
                              {ps.metrics_window ? (
                                <span className="ml-1 text-[8px] text-slate-500">
                                  {ps.metrics_window === "WF_OOS" ? "OOS" : "IS"}
                                  {ps.metrics_window === "WF_OOS" && typeof ps.is_trades === "number" ? ` · IS ${ps.is_trades}` : ""}
                                </span>
                              ) : null}
                              {ps.insufficient_evidence && (
                                <span className="ml-1 text-[8px] text-amber-300">(INSUFF &lt;100)</span>
                              )}
                            </td>
                            <td className="py-1 px-2">{fmtPf(ps.profit_factor)}</td>
                            <td
                              className={`py-1 px-2 font-bold ${
                                ps.expectancy_r > 0 ? "text-emerald-400" : "text-rose-400"
                              }`}
                            >
                              {Number(ps.expectancy_r || 0) >= 0 ? "+" : ""}
                              {Number(ps.expectancy_r || 0).toFixed(3)}R
                            </td>
                            <td className="py-1 px-2 text-slate-300">{ps.lifecycle_stage}</td>
                            <td className="py-1 pl-2 text-right">
                              {ps.can_send_to_shadow && (
                                <button
                                  onClick={() => handleSendComboIdToShadow(ps.combination_id, `${s.name} ${ps.symbol}`)}
                                  className="px-1.5 py-0.5 rounded bg-cyan-950/70 hover:bg-cyan-900 border border-cyan-600/60 text-cyan-200 text-[9px] font-bold"
                                >
                                  Send to SHADOW
                                </button>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <div className="text-[10px] text-slate-500 font-mono">
                    Invented for {s.symbol_scope} · awaiting Phase 4 Factory evaluation.
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      )}

      {/* VIEW 1: Pair x Setup Expectancy Heatmap + Per-Reason Rejection Histogram */}
      {viewMode === "HEATMAP" && (
        <div className="space-y-2.5 overflow-x-auto">
          {statusData?.fail_reason_histogram && Object.keys(statusData.fail_reason_histogram).length > 0 && (
            <div className="bg-slate-950/75 border border-slate-800/80 rounded-lg p-2 space-y-1 font-mono text-[10px]">
              <div className="text-[9px] text-slate-400 uppercase font-bold">
                Factory Rejection Histogram (Across Tested Combinations)
              </div>
              <div className="flex flex-wrap gap-1.5">
                {Object.entries(statusData.fail_reason_histogram)
                  .slice(0, 6)
                  .map(([reason, cnt]: [string, any]) => (
                    <span
                      key={reason}
                      className="px-2 py-0.5 rounded bg-amber-950/50 border border-amber-800/50 text-amber-200 text-[9px]"
                    >
                      {reason}: <strong className="text-white">{cnt}</strong>
                    </span>
                  ))}
              </div>
            </div>
          )}
          <table className="w-full text-left border-collapse font-mono text-[10px]">
            <thead>
              <tr className="text-slate-400 border-b border-slate-800">
                <th className="py-1.5 pr-2">Pair</th>
                {heatmapSetups.map((st) => (
                  <th key={st} className="py-1.5 px-1.5 text-center truncate max-w-[110px]" title={st}>
                    {st.replace("_v1", "").replace(/_/g, " ")}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {heatmapPairs.map((pair) => (
                <tr key={pair} className="border-b border-slate-800/40">
                  <td className="py-1.5 pr-2 font-bold text-slate-200 whitespace-nowrap">{pair}</td>
                  {heatmapSetups.map((setup) => {
                    const cell = heatmapMap[`${pair}__${setup}`];
                    const histStr =
                      cell?.fail_reason_histogram && Object.keys(cell.fail_reason_histogram).length > 0
                        ? " | Rejections: " +
                          Object.entries(cell.fail_reason_histogram)
                            .map(([k, v]) => `${k}=${v}`)
                            .join(", ")
                        : "";
                    return (
                      <td key={`${pair}-${setup}`} className="p-1">
                        <div
                          className={`rounded border p-1.5 text-center leading-tight ${cellColor(cell)}`}
                          title={
                            cell
                              ? `${pair} × ${setup}: ${cell.trials} trials, ${cell.best_trades}t (${cell.metrics_window === "WF_OOS" ? "WF OOS" : cell.metrics_window === "IS" ? "In-Sample" : "n/a"}, IS=${cell.best_is_trades ?? "-"} / OOS=${cell.best_oos_trades ?? "-"}), status=${cell.best_status}${histStr}`
                              : "Untested coverage gap"
                          }
                        >
                          {!cell || cell.asset_mismatch ? (
                            <div className="text-[9px] opacity-40" title="Restricted by asset class">N/A</div>
                          ) : cell.trials === 0 ? (
                            <div className="text-[9px] opacity-70">GAP (0t)</div>
                          ) : cell.insufficient_evidence || cell.best_expectancy_r === null ? (
                            <>
                              <div className="font-bold text-[9px]">INSUFFICIENT</div>
                              <div className="text-[8px] opacity-80">
                                {cell.best_trades}t {cell.metrics_window === "WF_OOS" ? "OOS" : cell.metrics_window === "IS" ? "IS" : ""} · {cell.trials} runs
                              </div>
                              {cell.top_fail_reason && (
                                <div className="text-[7px] opacity-70 truncate max-w-[100px] mx-auto">
                                  {cell.top_fail_reason}
                                </div>
                              )}
                            </>
                          ) : (
                            <>
                              <div className="font-bold">
                                {Number(cell.best_expectancy_r) >= 0 ? "+" : ""}
                                {Number(cell.best_expectancy_r).toFixed(2)}R
                              </div>
                              <div className="text-[8px] opacity-85">
                                PF {fmtPf(cell.best_profit_factor)} · {cell.best_trades}t{" "}
                                {cell.metrics_window === "WF_OOS" ? "OOS" : "IS"}
                              </div>
                            </>
                          )}
                        </div>
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
          {statusData?.last_cycle_summary && (
            <div className="mt-2 text-[10px] font-mono text-slate-400 bg-slate-950/70 border border-slate-800/70 rounded p-2">
              <span className="text-cyan-400 font-bold">Last cycle:</span> {statusData.last_cycle_summary}
            </div>
          )}
        </div>
      )}

      {/* VIEW 2: Operator Review Queue */}
      {viewMode === "QUEUE" && (
        <div className="space-y-2 max-h-[360px] overflow-y-auto pr-1">
          <div className="flex items-center justify-between text-[10px] font-mono text-slate-400 px-1">
            <span>Only approvable proposals stay PENDING; REJECTED/INSUFFICIENT_DATA auto-expire.</span>
            <button
              onClick={handleExpireStaleQueue}
              className="px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-amber-300 border border-slate-700 font-bold"
            >
              Expire Stale
            </button>
          </div>
          {pendingProposals.length === 0 ? (
            <div className="text-center text-slate-500 text-xs py-6 font-mono">
              No proposals awaiting review. Click &quot;Run 1 Trial&quot; or &quot;Invent 1&quot; above (uncheck &quot;Auto-Run Factory&quot; to queue proposals for review first).
            </div>
          ) : (
            pendingProposals.map((p) => (
              <div key={p.id} className="bg-slate-950/80 border border-slate-800 rounded-lg p-2.5 space-y-1.5 text-xs">
                <div className="flex items-center justify-between gap-2 font-mono">
                  <div className="font-bold text-white text-[11px] flex items-center gap-1.5 flex-wrap">
                    <span>
                      #{p.id} · {p.symbol} {p.timeframe} · <span className="text-cyan-300">{p.setup_type}</span>
                    </span>
                    <span
                      className={`px-1 py-0.2 rounded text-[9px] font-bold border ${
                        p.source === "LLM"
                          ? "bg-indigo-950/70 border-indigo-600/60 text-indigo-300"
                          : "bg-amber-950/60 border-amber-700/60 text-amber-300"
                      }`}
                    >
                      source={p.source || "TEMPLATE"}
                    </span>
                  </div>
                  <span className="px-1.5 py-0.5 rounded bg-slate-900 border border-slate-700 text-[9px] text-slate-300">
                    {p.lifecycle_stage || p.status}
                  </span>
                </div>
                <p className="text-[11px] text-slate-300">{p.rationale}</p>
                {p.metrics && (
                  <div className="flex flex-wrap gap-2 text-[10px] font-mono text-slate-400">
                    {p.metrics.insufficient_evidence ? (
                      <span className="text-amber-300 font-bold">INSUFFICIENT EVIDENCE ({p.metrics.trades}t)</span>
                    ) : (
                      <>
                        <span>Exp: <strong className={p.metrics.expectancy_r > 0 ? "text-emerald-400" : "text-rose-400"}>{Number(p.metrics.expectancy_r).toFixed(3)}R</strong></span>
                        <span>PF: <strong className="text-cyan-300">{fmtPf(p.metrics.profit_factor)}</strong></span>
                        <span>Trades: {p.metrics.trades}</span>
                        <span>DSR: {Number(p.metrics.deflated_sharpe).toFixed(2)}</span>
                      </>
                    )}
                  </div>
                )}

                {rejectingId === p.id ? (
                  <div className="space-y-1.5 pt-1 border-t border-slate-800">
                    <input
                      type="text"
                      value={rejectReason}
                      onChange={(e) => setRejectReason(e.target.value)}
                      placeholder="Why reject? (Feeds directly into next AI generation prompt)"
                      className="w-full bg-slate-900 border border-slate-700 rounded px-2 py-1 text-[11px] text-white"
                    />
                    <div className="flex items-center justify-between gap-2">
                      <label className="flex items-center gap-1 text-[10px] text-slate-300 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={rejectAlsoAddDont}
                          onChange={(e) => setRejectAlsoAddDont(e.target.checked)}
                        />
                        <span>Also save as active DONT rule</span>
                      </label>
                      <div className="flex gap-1">
                        <button
                          onClick={() => setRejectingId(null)}
                          className="px-2 py-0.5 rounded bg-slate-800 text-slate-300 text-[10px]"
                        >
                          Cancel
                        </button>
                        <button
                          onClick={() => handleConfirmRejectProposal(p)}
                          disabled={reviewingId === p.id}
                          className="px-2 py-0.5 rounded bg-rose-600 hover:bg-rose-500 text-white text-[10px] font-bold"
                        >
                          Confirm Reject
                        </button>
                      </div>
                    </div>
                  </div>
                ) : (
                  <div className="flex flex-wrap items-center gap-1.5 pt-1">
                    {(() => {
                      const stU = String(p.status || "").toUpperCase();
                      const lcU = String(p.lifecycle_stage || "").toUpperCase();
                      const revU = String(p.operator_review_status || "").toUpperCase();
                      const blockedApprove =
                        p.can_approve === false ||
                        stU === "REJECTED" ||
                        lcU === "REJECTED" ||
                        stU === "INSUFFICIENT_HISTORY" ||
                        stU === "INSUFFICIENT_DATA" ||
                        stU === "BLOCKED_NO_DATA" ||
                        stU === "DQ_BLOCKED" ||
                        revU === "REJECTED" ||
                        revU === "BLOCKED_NO_DATA" ||
                        Boolean(p.metrics?.insufficient_evidence);
                      return !blockedApprove ? (
                        <button
                          onClick={() => handleApproveProposal(p)}
                          disabled={reviewingId === p.id}
                          className="px-2 py-0.5 rounded bg-emerald-600 hover:bg-emerald-500 text-white text-[10px] font-bold flex items-center gap-1"
                        >
                          <CheckCircle2 className="w-3 h-3" />
                          <span>{p.status === "PROPOSED" ? "Approve & Run Factory" : "Approve"}</span>
                        </button>
                      ) : null;
                    })()}
                    <button
                      onClick={() => {
                        setRejectingId(p.id);
                        setRejectReason("");
                      }}
                      className="px-2 py-0.5 rounded bg-rose-950/70 hover:bg-rose-900 border border-rose-700/60 text-rose-300 text-[10px] font-bold flex items-center gap-1"
                    >
                      <XCircle className="w-3 h-3" />
                      <span>Reject + Reason</span>
                    </button>
                    {p.can_send_to_shadow && (
                      <button
                        onClick={() => handleSendCombinationToShadow(p)}
                        className="px-2 py-0.5 rounded bg-cyan-950/70 hover:bg-cyan-900 border border-cyan-600/60 text-cyan-300 text-[10px] font-bold flex items-center gap-1"
                      >
                        <ArrowUpCircle className="w-3 h-3" />
                        <span>Send to SHADOW</span>
                      </button>
                    )}
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      )}

      {/* VIEW 3: AI Research Notebook Log */}
      {viewMode === "NOTEBOOK" && (
        <div className="space-y-2 max-h-[380px] overflow-y-auto pr-1 font-mono text-[10px]">
          {/* Per-Model Pass Rate Summary */}
          {Array.isArray(statusData?.model_stats) && statusData.model_stats.length > 0 && (
            <div className="bg-slate-950/90 border border-indigo-900/60 rounded-lg p-2 space-y-1.5">
              <div className="text-[9px] uppercase tracking-wider text-indigo-300 font-bold">
                Pass Rate by Model (BACKTEST_PASSED / Tested)
              </div>
              <div className="flex flex-wrap gap-1.5">
                {statusData.model_stats.map((ms: any) => (
                  <div
                    key={ms.llm_model}
                    className="px-2 py-1 rounded bg-slate-900/90 border border-slate-800 text-[9px] flex items-center gap-1.5"
                  >
                    <span className="font-bold text-indigo-200">{ms.llm_model}</span>
                    <span className="text-slate-400">
                      {ms.passed_count}/{ms.tested_count} tested
                    </span>
                    <span
                      className={`font-bold ${
                        ms.pass_rate_pct > 0 ? "text-emerald-400" : "text-slate-400"
                      }`}
                    >
                      {Number(ms.pass_rate_pct || 0).toFixed(1)}%
                    </span>
                    <span className="text-slate-500">({ms.total_proposals} total)</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {proposals.length === 0 ? (
            <div className="text-center text-slate-500 text-xs py-6">
              Notebook is empty. Start the loop or run 1 trial to record why each next test was chosen.
            </div>
          ) : (
            proposals.map((p) => (
              <div key={p.id} className="bg-slate-950/70 border border-slate-800/80 rounded-lg p-2 space-y-1">
                <div className="flex items-center justify-between gap-2 flex-wrap">
                  <span className="font-bold text-slate-100 flex items-center gap-1.5 flex-wrap">
                    <span>
                      #{p.id} {p.symbol} {p.timeframe} · {p.setup_type}
                      {p.parent_id ? <span className="text-indigo-400"> (from #{p.parent_id})</span> : null}
                    </span>
                    <span
                      className={`px-1 py-0.2 rounded text-[8px] font-bold border ${
                        p.source === "LLM"
                          ? "bg-indigo-950/70 border-indigo-600/60 text-indigo-300"
                          : p.source === "DATA_GATE"
                          ? "bg-slate-900 border-slate-700 text-slate-400"
                          : "bg-amber-950/60 border-amber-700/60 text-amber-300"
                      }`}
                    >
                      source={p.source || "TEMPLATE"}
                    </span>
                    {p.llm_model && p.llm_model !== p.source && (
                      <span className="px-1 py-0.2 rounded text-[8px] font-bold border bg-slate-900 border-indigo-800/60 text-indigo-200">
                        model={p.llm_model}
                      </span>
                    )}
                  </span>
                  <div className="flex items-center gap-1.5">
                    {(p.status === "INSUFFICIENT_HISTORY" || p.status === "BLOCKED_NO_DATA") && (
                      <button
                        onClick={() => handleBackfillNow(p.symbol, p.timeframe)}
                        disabled={backfillingKey === `${p.symbol}__${p.timeframe}`}
                        className="px-1.5 py-0.5 rounded bg-cyan-950/80 hover:bg-cyan-900 border border-cyan-600/60 text-cyan-200 text-[9px] font-bold disabled:opacity-50"
                      >
                        {backfillingKey === `${p.symbol}__${p.timeframe}` ? "Backfilling..." : "Backfill now"}
                      </button>
                    )}
                    <span
                      className={`px-1.5 py-0.5 rounded text-[9px] font-bold ${
                        p.status === "TESTED"
                          ? "bg-emerald-950/60 text-emerald-300"
                          : p.status === "FILTERED_BY_RULE" || p.status === "REJECTED" || p.status === "LLM_ERROR"
                          ? "bg-rose-950/60 text-rose-300"
                          : p.status === "DEDUPED" || p.status === "INSUFFICIENT_HISTORY" || p.status === "BLOCKED_NO_DATA"
                          ? "bg-amber-950/60 text-amber-300"
                          : "bg-slate-900 text-slate-300"
                      }`}
                    >
                      {p.lifecycle_stage || p.status}
                    </span>
                  </div>
                </div>
                {backfillResults[`${p.symbol}__${p.timeframe}`] && (
                  <div className="text-[9px] bg-slate-900/90 border border-cyan-800/60 rounded px-2 py-1 text-cyan-200">
                    {backfillResults[`${p.symbol}__${p.timeframe}`].error ? (
                      <span className="text-rose-300">
                        Backfill error: {backfillResults[`${p.symbol}__${p.timeframe}`].error}
                      </span>
                    ) : (
                      <span>
                        Backfill result:{" "}
                        {(
                          backfillResults[`${p.symbol}__${p.timeframe}`].bars_stored ??
                          backfillResults[`${p.symbol}__${p.timeframe}`].bars_saved ??
                          backfillResults[`${p.symbol}__${p.timeframe}`].bars_fetched ??
                          0
                        ).toLocaleString()}{" "}
                        bars ({Number(backfillResults[`${p.symbol}__${p.timeframe}`].coverage_days || 0).toFixed(0)}d) ·{" "}
                        {(
                          backfillResults[`${p.symbol}__${p.timeframe}`].actual_earliest_utc ||
                          backfillResults[`${p.symbol}__${p.timeframe}`].earliest_bar_utc ||
                          "n/a"
                        ).slice(0, 10)}{" "}
                        →{" "}
                        {(
                          backfillResults[`${p.symbol}__${p.timeframe}`].actual_latest_utc ||
                          backfillResults[`${p.symbol}__${p.timeframe}`].latest_bar_utc ||
                          "n/a"
                        ).slice(0, 10)}{" "}
                        · DQ:{" "}
                        {backfillResults[`${p.symbol}__${p.timeframe}`].quality_passed ? "PASS" : "FAIL"}
                      </span>
                    )}
                  </div>
                )}
                {p.selection_reason && (
                  <div className="text-cyan-300/90">
                    <span className="text-slate-500">WHY CHOSEN:</span> {p.selection_reason}
                  </div>
                )}
                <div className="text-slate-300">
                  <span className="text-slate-500">HYPOTHESIS:</span> {p.rationale}
                </div>
                {p.filter_reason && (
                  <div className="text-rose-300">
                    <span className="text-slate-500">FILTERED / NOTE:</span> {p.filter_reason}
                  </div>
                )}
                {p.operator_review_reason && (
                  <div className="text-amber-300">
                    <span className="text-slate-500">OPERATOR ({p.operator_review_status}):</span> {p.operator_review_reason}
                  </div>
                )}
                <div className="text-[9px] text-slate-500 flex justify-between">
                  <span>
                    Session: {p.spec?.session_window || "ALL"} · HTF: {p.spec?.htf_filter || "NONE"} · Trail:{" "}
                    {p.spec?.exit_profile?.trail_mode || "HWM_TIERS"}
                  </span>
                  <span>{p.created_at_ist || ""}</span>
                </div>
              </div>
            ))
          )}
        </div>
      )}

      {/* VIEW 4: LLM Guidance Rules (DO / DONT) with Parsed matcher_json Confirmation & Bulk Actions */}
      {viewMode === "RULES" && (
        <div className="space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg bg-slate-950/70 border border-slate-800 text-[10px] font-mono text-slate-300">
            <span>
              <strong className="text-emerald-300">{rules.filter((r) => r.active).length}</strong> active ·{" "}
              <strong className={rules.some((r) => !r.active) ? "text-amber-300" : "text-slate-400"}>
                {rules.filter((r) => !r.active).length}
              </strong>{" "}
              inactive LLM guidance rule(s) (separate from Live Gate Rules).
            </span>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                disabled={!rules.some((r) => !r.active && r.confirmed)}
                onClick={() => handleBulkRuleAction("ACTIVATE_CONFIRMED")}
                title="Activate all confirmed inactive LLM guidance rules"
                className="px-2 py-0.5 rounded bg-emerald-700 hover:bg-emerald-600 text-white font-bold disabled:opacity-35 disabled:cursor-not-allowed"
              >
                Activate Confirmed ({rules.filter((r) => !r.active && r.confirmed).length})
              </button>
              <button
                type="button"
                disabled={!rules.some((r) => !r.active)}
                onClick={() => handleBulkRuleAction("DELETE_INACTIVE")}
                title="Delete all inactive LLM guidance rules"
                className="px-2 py-0.5 rounded bg-rose-950 hover:bg-rose-900 border border-rose-700/60 text-rose-200 font-bold disabled:opacity-35 disabled:cursor-not-allowed"
              >
                Delete Inactive ({rules.filter((r) => !r.active).length})
              </button>
            </div>
          </div>
          <form onSubmit={handlePreviewRule} className="bg-slate-950/70 border border-slate-800 rounded-lg p-2.5 space-y-2 text-[11px]">
            <div className="grid grid-cols-4 gap-1.5 font-mono text-[10px]">
              <select
                value={ruleType}
                onChange={(e) => {
                  setRuleType(e.target.value as "DO" | "DONT");
                  setParsedPreview(null);
                }}
                className="bg-slate-900 border border-slate-700 rounded px-1.5 py-1 text-white font-bold"
              >
                <option value="DONT">DONT (Filter)</option>
                <option value="DO">DO (Guide)</option>
              </select>
              <select
                value={scopePair}
                onChange={(e) => {
                  setScopePair(e.target.value);
                  setParsedPreview(null);
                }}
                className="bg-slate-900 border border-slate-700 rounded px-1.5 py-1 text-slate-200"
              >
                <option value="ALL">All Pairs</option>
                {ALL_PAIRS.map((p) => (
                  <option key={p} value={p}>{p}</option>
                ))}
              </select>
              <select
                value={scopeSetup}
                onChange={(e) => {
                  setScopeSetup(e.target.value);
                  setParsedPreview(null);
                }}
                className="bg-slate-900 border border-slate-700 rounded px-1.5 py-1 text-slate-200"
              >
                <option value="ALL">All Setups</option>
                {ALL_SETUPS.map((s) => (
                  <option key={s.id} value={s.id}>{s.label}</option>
                ))}
              </select>
              <select
                value={scopeSession}
                onChange={(e) => {
                  setScopeSession(e.target.value);
                  setParsedPreview(null);
                }}
                className="bg-slate-900 border border-slate-700 rounded px-1.5 py-1 text-slate-200"
              >
                {SESSIONS.map((sess) => (
                  <option key={sess} value={sess}>
                    {sess === "ALL" ? "All Sessions" : sess}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex gap-1.5">
              <input
                type="text"
                value={ruleText}
                onChange={(e) => {
                  setRuleText(e.target.value);
                  setParsedPreview(null);
                }}
                placeholder="e.g., Don't trade GOLD# breakouts during ASIA session"
                className="flex-1 bg-slate-900 border border-slate-700 rounded px-2 py-1 text-[11px] text-white"
              />
              <button
                type="submit"
                disabled={addingRule || !ruleText.trim()}
                className="px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-cyan-300 border border-cyan-700/60 font-bold text-[11px] flex items-center gap-1 disabled:opacity-50"
              >
                <Plus className="w-3.5 h-3.5" />
                <span>Parse &amp; Preview</span>
              </button>
              <button
                type="button"
                onClick={handleTestDraftRule}
                disabled={testingRule || !ruleText.trim()}
                className="px-2.5 py-1 rounded bg-amber-950/70 hover:bg-amber-900 text-amber-200 border border-amber-700/60 font-bold text-[11px] disabled:opacity-50"
              >
                {testingRule ? "Testing..." : "Test Rule"}
              </button>
            </div>

            {/* Parsed matcher_json Confirmation Gate (required before rule activates) */}
            {parsedPreview && (
              <div className="bg-slate-900/90 border border-cyan-700/60 rounded-lg p-2 space-y-2">
                <div className="flex items-center justify-between text-[10px] font-mono">
                  <span className="text-cyan-300 font-bold">
                    PARSED matcher_json — Confirm before activating:
                  </span>
                  <div className="flex gap-1.5">
                    <button
                      type="button"
                      onClick={() => setParsedPreview(null)}
                      className="px-2 py-0.5 rounded bg-slate-800 text-slate-300"
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      onClick={handleConfirmAndActivateNewRule}
                      disabled={addingRule}
                      className="px-2.5 py-0.5 rounded bg-emerald-600 hover:bg-emerald-500 text-white font-bold"
                    >
                      Confirm &amp; Activate Rule
                    </button>
                  </div>
                </div>
                <pre className="text-[10px] font-mono text-slate-200 bg-slate-950 rounded p-2 overflow-x-auto">
                  {JSON.stringify(parsedPreview, null, 2)}
                </pre>
              </div>
            )}
          </form>

          {/* Test Rule Dry-Run Results */}
          {ruleTestResult && (
            <div className="bg-amber-950/30 border border-amber-700/60 rounded-lg p-2 space-y-1.5 font-mono text-[10px]">
              <div className="flex items-center justify-between text-amber-200 font-bold">
                <span>
                  Dry-Run ({ruleTestResult.label}): Would have blocked {ruleTestResult.blocked_count} /{" "}
                  {ruleTestResult.total_checked} past proposal(s)
                </span>
                <button
                  onClick={() => setRuleTestResult(null)}
                  className="text-slate-400 hover:text-white text-[9px]"
                >
                  Dismiss
                </button>
              </div>
              {Array.isArray(ruleTestResult.blocked_proposals) && ruleTestResult.blocked_proposals.length > 0 ? (
                <div className="space-y-1 max-h-28 overflow-y-auto">
                  {ruleTestResult.blocked_proposals.map((bp: any) => (
                    <div key={bp.proposal_id} className="bg-slate-950/80 rounded px-2 py-1 text-slate-200">
                      <span className="text-rose-300 font-bold">#{bp.proposal_id}</span> {bp.symbol} {bp.timeframe} ·{" "}
                      {bp.setup_type} ({bp.session_window}) — <span className="text-slate-400">{bp.status}</span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="text-slate-400">0 past proposals matched this rule.</div>
              )}
            </div>
          )}

          <div className="space-y-1.5 max-h-[240px] overflow-y-auto pr-1">
            {rules.length === 0 ? (
              <div className="text-center text-slate-500 text-xs py-4 font-mono">
                No operator rules defined yet. Parse, test, and confirm a DONT rule to filter matching AI proposals before testing.
              </div>
            ) : (
              rules.map((r) => (
                <div
                  key={r.id}
                  className={`flex items-start justify-between gap-2 p-2 rounded-lg border text-[11px] ${
                    r.active ? "bg-slate-950/80 border-slate-800" : "bg-slate-950/30 border-slate-900 opacity-75"
                  }`}
                >
                  <div className="space-y-0.5 min-w-0 flex-1">
                    <div className="flex items-center gap-1.5 font-mono text-[9px] flex-wrap">
                      <span
                        className={`px-1.5 py-0.5 rounded font-bold ${
                          r.rule_type === "DONT"
                            ? "bg-rose-950 text-rose-300 border border-rose-700/60"
                            : "bg-emerald-950 text-emerald-300 border border-emerald-700/60"
                        }`}
                      >
                        {r.rule_type}
                      </span>
                      {!r.confirmed && (
                        <span className="px-1.5 py-0.5 rounded bg-amber-950 text-amber-300 border border-amber-700/60 font-bold">
                          UNCONFIRMED DRAFT
                        </span>
                      )}
                      <span className="text-slate-400">
                        {r.scope_pair} · {r.scope_setup} · {r.scope_session}
                      </span>
                    </div>
                    <div className="text-slate-200">{r.rule_text}</div>
                    {r.matcher && (
                      <div className="text-[9px] font-mono text-slate-500 truncate" title={JSON.stringify(r.matcher)}>
                        matcher: {JSON.stringify(r.matcher)}
                      </div>
                    )}
                  </div>
                  <div className="flex items-center gap-1 shrink-0">
                    <button
                      onClick={() => handleTestSavedRule(r)}
                      disabled={testingRule}
                      className="px-1.5 py-0.5 rounded bg-amber-950/60 hover:bg-amber-900 text-amber-200 border border-amber-800/60 text-[10px] font-mono"
                    >
                      Test
                    </button>
                    {!r.confirmed ? (
                      <button
                        onClick={() => handleConfirmSavedRule(r)}
                        className="px-1.5 py-0.5 rounded bg-emerald-600 hover:bg-emerald-500 text-white text-[10px] font-mono font-bold"
                      >
                        Confirm
                      </button>
                    ) : (
                      <button
                        onClick={() => handleToggleRule(r)}
                        className="px-1.5 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-[10px] font-mono text-slate-300"
                      >
                        {r.active ? "Active" : "Paused"}
                      </button>
                    )}
                    <button
                      onClick={() => handleDeleteRule(r.id)}
                      className="p-1 text-slate-500 hover:text-rose-400"
                      title="Delete Rule"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
      )}
    </div>
  );
};
