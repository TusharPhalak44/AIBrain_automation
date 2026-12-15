import React, { useState, useEffect } from "react";
import {
  Code,
  ShieldCheck,
  Play,
  Save,
  CheckCircle2,
  AlertCircle,
  FileCode,
  BarChart2,
  DollarSign,
  TrendingUp,
  TrendingDown,
  Trophy,
  BookmarkPlus,
  Trash2,
  UploadCloud,
  Check,
  Zap,
} from "lucide-react";
import { fmtUsd, fmtPct, fmtPf, safeArr } from "../../utils/format";
import { INSTRUMENTS } from "../../constants/instruments";
import { api } from "../../services/api";
import { useToast } from "../Toast";
import { StrategyLeaderboardPanel } from "./StrategyLeaderboardPanel";
import { AIResearchPanel } from "./AIResearchPanel";

interface StrategyLabTabProps {
  selectedSymbol: string;
}

export const StrategyLabTab: React.FC<StrategyLabTabProps> = ({
  selectedSymbol,
}) => {
  const [strategies, setStrategies] = useState<any[]>([]);
  const [selectedStrategyId, setSelectedStrategyId] = useState<number | null>(null);
  const [strategyCode, setStrategyCode] = useState<string>("");
  const [strategyName, setStrategyName] = useState<string>("My Custom Strategy");
  const [targetMode, setTargetMode] = useState<string>("BOTH");
  const toast = useToast();

  // AST Validation State
  const [isValidating, setIsValidating] = useState(false);
  const [validationResult, setValidationResult] = useState<{
    valid: boolean;
    message?: string;
  } | null>(null);

  // Backtest State (Phase 3 Unified Backtester)
  const [backtestSymbol, setBacktestSymbol] = useState(selectedSymbol);
  const [backtestTf, setBacktestTf] = useState("M15");
  const [testMode, setTestMode] = useState("PIPELINE_REPLAY");
  const [combineMode, setCombineMode] = useState("STRATEGY_AS_TRIGGER");
  const [walkForward, setWalkForward] = useState(false);
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [barsCount, setBarsCount] = useState(500);
  const [riskPct, setRiskPct] = useState(1.0);
  const [isRunningBacktest, setIsRunningBacktest] = useState(false);
  const [isComparing, setIsComparing] = useState(false);
  const [backtestResult, setBacktestResult] = useState<any | null>(null);
  const [compareResult, setCompareResult] = useState<any | null>(null);
  const [showApplyConfirm, setShowApplyConfirm] = useState(false);
  const [applySlot, setApplySlot] = useState<"SCALP" | "SWING">("SCALP");
  const [isApplyingLive, setIsApplyingLive] = useState(false);
  const [isSendingForensics, setIsSendingForensics] = useState(false);

  // Strategy Lab sub-tab state (2 focused views: Auto-Research & Sandbox | Leaderboard & Promotion)
  const [labSubTab, setLabSubTab] = useState<"BACKTESTER" | "LEADERBOARD">("BACKTESTER");

  // Saved Vault Leaderboard State
  const [savedVault, setSavedVault] = useState<any[]>([]);
  const [savedStrategiesList, setSavedStrategiesList] = useState<any[]>([]);
  const [deployingId, setDeployingId] = useState<number | null>(null);
  const [isSavingSnapshot, setIsSavingSnapshot] = useState(false);
  const [snapshotLabel, setSnapshotLabel] = useState("");
  const [showSaveModal, setShowSaveModal] = useState(false);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [isDeletingStrategy, setIsDeletingStrategy] = useState(false);
  const [isRestoringDefaults, setIsRestoringDefaults] = useState(false);

  useEffect(() => {
    fetchStrategies();
    fetchSavedVault();
  }, []);

  useEffect(() => {
    setBacktestSymbol(selectedSymbol);
  }, [selectedSymbol]);

  const fetchStrategies = async () => {
    try {
      const data = safeArr<any>(await api.strategies.list());
      setStrategies(data);
      if (data.length > 0 && selectedStrategyId === null) {
        setSelectedStrategyId(data[0].id);
        setStrategyCode(data[0].python_code);
        setStrategyName(data[0].name);
        setTargetMode(data[0].target_mode || "BOTH");
      }
    } catch (e: any) {
      console.error("Failed to load strategies:", e);
    }
  };

  const fetchSavedVault = async () => {
    try {
      const [vaultData, stratsData] = await Promise.all([
        api.strategies.getSavedVault().catch(() => []),
        api.aiBrain.getSavedStrategies().catch(() => []),
      ]);
      setSavedVault(safeArr<any>(vaultData));
      setSavedStrategiesList(safeArr<any>(stratsData));
    } catch (e: any) {
      console.error("Failed to load saved vault:", e);
    }
  };

  const handleSelectStrategy = (id: number) => {
    const s = strategies.find((item) => item.id === id);
    if (s) {
      setSelectedStrategyId(s.id);
      setStrategyCode(s.python_code);
      setStrategyName(s.name);
      setTargetMode(s.target_mode || "BOTH");
      setValidationResult(null);
    }
  };

  const handleValidateAST = async () => {
    setIsValidating(true);
    try {
      const data = await api.strategies.validate(strategyCode);
      setValidationResult({
        valid: data.valid,
        message: data.message || data.error,
      });
      if (data.valid) {
        toast.success("AST Guard Passed", "Strategy syntax and AST security verified clean.");
      } else {
        toast.warning("AST Guard Blocked", data.message || data.error);
      }
    } catch (e: any) {
      setValidationResult({
        valid: false,
        message: e.message || "Failed to connect to AST validator",
      });
      toast.error("Validation Error", e.message || String(e));
    } finally {
      setIsValidating(false);
    }
  };

  const handleSaveStrategy = async () => {
    try {
      const currentStrat = strategies.find((s) => s.id === selectedStrategyId);
      if (selectedStrategyId && currentStrat && !currentStrat.is_builtin) {
        await api.strategies.update(selectedStrategyId, {
          name: strategyName,
          target_mode: targetMode,
          python_code: strategyCode,
        });
        toast.success("Strategy Updated", `Updated custom strategy "${strategyName}" in MySQL.`);
      } else {
        const res = await api.strategies.create({
          name: strategyName,
          target_mode: targetMode,
          python_code: strategyCode,
        });
        if (res?.id) setSelectedStrategyId(res.id);
        toast.success("Strategy Saved", `Strategy "${strategyName}" persisted to MySQL.`);
      }
      fetchStrategies();
    } catch (e: any) {
      toast.error("Save Failed", e.message || String(e));
    }
  };

  const handleDeleteStrategy = async () => {
    if (!selectedStrategyId) return;
    setIsDeletingStrategy(true);
    try {
      await api.strategies.delete(selectedStrategyId);
      toast.success("Strategy Deleted", `Strategy #${selectedStrategyId} removed.`);
      setShowDeleteConfirm(false);
      setSelectedStrategyId(null);
      await fetchStrategies();
    } catch (e: any) {
      toast.error("Delete Failed", e.message || String(e));
    } finally {
      setIsDeletingStrategy(false);
    }
  };

  const handleRestoreDefaults = async () => {
    setIsRestoringDefaults(true);
    try {
      const res = await api.strategies.restoreDefaults();
      toast.success("Templates Restored", res.message || "Default starter strategies restored.");
      await fetchStrategies();
    } catch (e: any) {
      toast.error("Restore Failed", e.message || String(e));
    } finally {
      setIsRestoringDefaults(false);
    }
  };

  const handleRunBacktest = async () => {
    setIsRunningBacktest(true);
    setBacktestResult(null);
    try {
      const payload: any = {
        symbol: backtestSymbol,
        timeframe: backtestTf,
        test_mode: testMode,
        combine_mode: combineMode,
        walk_forward: walkForward,
        bars_count: barsCount,
        risk_pct: riskPct,
      };
      if (combineMode !== "AI_RULES_ONLY") {
        payload.strategy_code = strategyCode;
        if (selectedStrategyId) {
          payload.strategy_id = selectedStrategyId;
        }
      }
      if (dateFrom) payload.date_from = dateFrom;
      if (dateTo) payload.date_to = dateTo;

      const data = await api.strategies.backtest(payload);
      setBacktestResult(data);
      setSnapshotLabel(`${strategyName} [${combineMode}] - ${backtestSymbol} (${fmtPct(data.net_roi_pct, true)})`);
      toast.success("Backtest Completed", `${combineMode} (${data.replay_mode_label || "deterministic"}) on ${backtestSymbol} (${backtestTf}) finished.`);
    } catch (e: any) {
      toast.error("Backtest Failed", e.message || String(e));
    } finally {
      setIsRunningBacktest(false);
    }
  };

  const handleCompareModes = async () => {
    setIsComparing(true);
    setCompareResult(null);
    try {
      const payload: any = {
        symbol: backtestSymbol,
        timeframe: backtestTf,
        test_mode: testMode,
        bars_count: barsCount,
      };
      if (strategyCode) payload.strategy_code = strategyCode;
      if (selectedStrategyId) payload.strategy_id = selectedStrategyId;
      if (dateFrom) payload.date_from = dateFrom;
      if (dateTo) payload.date_to = dateTo;
      const data = await api.strategies.compare(payload);
      setCompareResult(data);
      toast.success("Mode Comparison Complete", `Compared all 4 combine modes on ${backtestSymbol}.`);
    } catch (e: any) {
      toast.error("Comparison Failed", e.message || String(e));
    } finally {
      setIsComparing(false);
    }
  };

  const handleCsvUpload = async (evt: React.ChangeEvent<HTMLInputElement>) => {
    const file = evt.target.files?.[0];
    if (!file) return;
    try {
      const csvText = await file.text();
      const res = await api.strategies.uploadOhlcv({
        symbol: backtestSymbol,
        timeframe: backtestTf,
        csv_text: csvText,
      });
      toast.success("OHLCV Cached", `Validated & cached ${res.bars_cached} real bars for ${res.symbol} (${res.timeframe}).`);
    } catch (e: any) {
      toast.error("CSV Upload Rejected", e.message || String(e));
    } finally {
      evt.target.value = "";
    }
  };

  const handleConfirmApplyToLive = async () => {
    if (!selectedStrategyId) {
      toast.warning("Save Strategy First", "Save the strategy script to MySQL before assigning it to live bots.");
      return;
    }
    setIsApplyingLive(true);
    try {
      const payload = applySlot === "SCALP" ? { scalp_strategy_id: selectedStrategyId } : { swing_strategy_id: selectedStrategyId };
      await api.pairs.assignStrategy(backtestSymbol, payload);
      toast.success("Applied to Live Bot", `Assigned "${strategyName}" to ${backtestSymbol} (${applySlot}).`);
      setShowApplyConfirm(false);
    } catch (e: any) {
      toast.error("Apply Failed", e.message || String(e));
    } finally {
      setIsApplyingLive(false);
    }
  };

  const handleSendLosingTradesToForensics = async () => {
    if (!backtestResult?.backtest_run_id) {
      toast.warning("No Backtest Run", "Run a backtest first before sending losing trades to AI Forensics.");
      return;
    }
    setIsSendingForensics(true);
    try {
      const res = await api.ai.analyzeBacktestLosses(backtestResult.backtest_run_id);
      toast.success(
        "AI Forensics Complete",
        `Analyzed ${res.autopsies_created ?? 0} losing/low-R trade(s) from run #${backtestResult.backtest_run_id}. View them in Trade Book → Trade Autopsies.`
      );
    } catch (e: any) {
      toast.error("Forensics Failed", e.message || String(e));
    } finally {
      setIsSendingForensics(false);
    }
  };

  const handleSaveSnapshot = async () => {
    if (!backtestResult) return;
    setIsSavingSnapshot(true);
    try {
      const label = snapshotLabel || `${strategyName} [${backtestSymbol}]`;

      // 1. Save to dedicated SavedStrategy vault table
      try {
        await api.aiBrain.createSavedStrategy({
          name: label,
          strategy_code: strategyCode,
          mode: targetMode,
          planning_tf: backtestTf,
          execution_tf: backtestTf === "H4" ? "H1" : "M5",
          symbols: [backtestSymbol],
          rules_summary: `Empirical $100 backtest on ${backtestSymbol} (${backtestTf}) with ${backtestResult.total_trades} trades.`,
          tested_net_pnl: backtestResult.net_pnl_usd,
          profit_factor: backtestResult.profit_factor || 1.0,
          win_rate_pct: backtestResult.win_rate_pct,
          total_r: backtestResult.total_r || 0.0,
          max_drawdown_pct: backtestResult.max_dd_pct,
          sample_trades_count: backtestResult.total_trades,
          test_source: "BACKTEST_XM",
          is_active_live: false,
        });
      } catch (err) {
        console.warn("Could not save to saved_strategies endpoint:", err);
      }

      // 2. Also save to BacktestRun snapshot for leaderboard table
      await api.strategies.saveSnapshot({
        backtest_run_id: backtestResult.backtest_run_id,
        strategy_id: selectedStrategyId || undefined,
        custom_label: label,
        symbol: backtestResult.symbol,
        timeframe: backtestResult.timeframe,
        test_mode: backtestResult.test_mode,
        strategy_code: strategyCode,
        metrics: backtestResult,
      });

      toast.success("Vault Snapshot Saved", `Strategy "${label}" bookmarked into MySQL PnL Vault.`);
      setShowSaveModal(false);
      setSnapshotLabel("");
      await fetchSavedVault();
    } catch (e: any) {
      toast.error("Bookmark Failed", e.message || String(e));
    } finally {
      setIsSavingSnapshot(false);
    }
  };

  const handleSendToShadow = async (item: any) => {
    setDeployingId(item.id);
    try {
      const res = await api.aiBrain.sendSavedStrategyToShadow(item.id, {
        combination_id: item.combination_id || undefined,
        approved_by: "operator",
        reason: `Sent vault card "${item.name}" to SHADOW`,
      });
      toast.success(
        "Sent to SHADOW (Signal-Only)",
        res?.message || `Strategy "${item.name}" entered SHADOW via PromotionManager (LIVE requires manual approval gate).`
      );
      await fetchSavedVault();
    } catch (e: any) {
      toast.error("Send to SHADOW Blocked", e.message || String(e));
    } finally {
      setDeployingId(null);
    }
  };

  const handleLoadVaultStrategy = (item: any) => {
    const code = item.strategy_code || item.strategy_code_snapshot;
    if (code) {
      setStrategyCode(code);
      setStrategyName(item.name || item.custom_label || "Loaded Strategy");
      if (item.symbols && item.symbols.length > 0) {
        setBacktestSymbol(item.symbols[0]);
      } else if (item.symbol) {
        setBacktestSymbol(item.symbol);
      }
      if (item.planning_tf) {
        setBacktestTf(item.planning_tf);
      } else if (item.timeframe) {
        setBacktestTf(item.timeframe);
      }
      if (item.mode) {
        setTargetMode(item.mode);
      }
      toast.success("Strategy Loaded", `Loaded "${item.name || item.custom_label}" into Python Editor.`);
      window.scrollTo({ top: 0, behavior: "smooth" });
    }
  };

  const handleDeleteSavedStrategy = async (id: number) => {
    try {
      await api.aiBrain.deleteSavedStrategy(id);
      toast.info("Strategy Removed", `Strategy #${id} removed from vault.`);
      await fetchSavedVault();
    } catch (e: any) {
      toast.error("Delete Failed", e.message || String(e));
    }
  };

  const handleDeleteVaultItem = async (id: number) => {
    try {
      await api.strategies.deleteSavedVault(id);
      toast.info("Vault Entry Removed", `Snapshot #${id} deleted.`);
      await fetchSavedVault();
    } catch (e: any) {
      toast.error("Delete Failed", e.message || String(e));
    }
  };

  const handleLoadVaultCode = (item: any) => {
    if (item.strategy_code_snapshot) {
      setStrategyCode(item.strategy_code_snapshot);
      setStrategyName(item.custom_label || "Loaded Strategy");
      setBacktestSymbol(item.symbol);
      setBacktestTf(item.timeframe);
      toast.success("Strategy Loaded", `Loaded code snapshot for "${item.custom_label}" into editor.`);
    }
  };

  const handleAssignPairStrategy = async (symbol: string, strategyId: number, slot: "SCALP" | "SWING") => {
    try {
      const payload = slot === "SCALP" ? { scalp_strategy_id: strategyId } : { swing_strategy_id: strategyId };
      await api.pairs.assignStrategy(symbol, payload);
      toast.success("Strategy Assigned", `Assigned strategy #${strategyId} to ${symbol} as ${slot}.`);
    } catch (e: any) {
      toast.error("Assignment Failed", e.message || String(e));
    }
  };

  // Helper for mini SVG equity curve
  const renderMiniEquityCurve = (curve: any[]) => {
    if (!curve || curve.length < 2) return null;
    const values = curve.map((c) => Number(c.equity));
    const minVal = Math.min(...values);
    const maxVal = Math.max(...values);
    const range = maxVal - minVal || 1.0;
    const width = 380;
    const height = 65;

    const points = values
      .map((val, idx) => {
        const x = (idx / (values.length - 1)) * width;
        const y = height - ((val - minVal) / range) * (height - 10) - 5;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");

    const isPositive = values[values.length - 1] >= values[0];
    const strokeColor = isPositive ? "#34D399" : "#F87171";

    return (
      <div className="bg-slate-950 p-2.5 rounded-lg border border-slate-800/80">
        <div className="flex justify-between items-center text-[10px] text-slate-400 mb-1">
          <span className="font-semibold text-slate-300">Equity Curve ($100 Compounding)</span>
          <span className="font-mono">{fmtUsd(values[values.length - 1])}</span>
        </div>
        <svg viewBox={`0 0 ${width} ${height}`} className="w-full h-16 overflow-visible">
          <polyline
            fill="none"
            stroke={strokeColor}
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            points={points}
          />
        </svg>
      </div>
    );
  };

  return (
    <div className="space-y-4">
      {/* Strategy Lab Workspace Sub-Tab Bar (2 focused views) */}
      <div className="flex flex-wrap items-center justify-between gap-2 bg-[#121824] border border-slate-800 rounded-xl px-3 py-2">
        <div className="flex items-center gap-1.5">
          <button
            onClick={() => setLabSubTab("BACKTESTER")}
            className={`px-3 py-1.5 rounded-lg text-xs font-bold transition ${
              labSubTab === "BACKTESTER"
                ? "bg-blue-600 text-white shadow"
                : "bg-slate-900 text-slate-400 hover:text-white"
            }`}
          >
            Sandbox &amp; AI Auto-Research
          </button>
          <button
            onClick={() => setLabSubTab("LEADERBOARD")}
            className={`px-3 py-1.5 rounded-lg text-xs font-bold transition ${
              labSubTab === "LEADERBOARD"
                ? "bg-emerald-600 text-white shadow"
                : "bg-slate-900 text-slate-400 hover:text-white"
            }`}
          >
            Leaderboard &amp; Promotion
          </button>
        </div>
        <span className="text-[11px] font-mono text-slate-400">
          Python Sandbox · Phase 4 Factory · AI Auto-Research · SHADOW → DEMO → Manual LIVE Approval
        </span>
      </div>

      {labSubTab === "LEADERBOARD" && <StrategyLeaderboardPanel />}

      {/* Top Grid: Python Strategy Sandbox (5 cols) + Autonomous AI Strategy Lab (7 cols) */}
      {labSubTab === "BACKTESTER" && (
      <>
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        {/* Left: Strategy Code Editor & Security Verification (5 cols) */}
        <div className="lg:col-span-5 bg-[#121824] border border-slate-800 rounded-xl p-4 flex flex-col space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-3">
            <div className="flex items-center gap-2">
              <Code className="w-5 h-5 text-blue-400" />
              <span className="font-bold text-white text-sm">PYTHON STRATEGY SANDBOX</span>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <select
                value={selectedStrategyId || ""}
                onChange={(e) => handleSelectStrategy(Number(e.target.value))}
                className="bg-slate-900 border border-slate-800 text-slate-200 text-xs rounded-lg px-2.5 py-1 font-semibold"
              >
                {strategies.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.is_builtin ? "[Built-in] " : "[Custom] "}
                    {s.name} ({s.target_mode})
                  </option>
                ))}
              </select>

              <button
                onClick={() => setShowDeleteConfirm(true)}
                disabled={!selectedStrategyId}
                className="flex items-center gap-1 px-2.5 py-1 bg-red-950/60 hover:bg-red-900 border border-red-800 text-red-400 font-bold rounded-lg text-xs transition disabled:opacity-50"
                title="Delete Strategy"
              >
                <Trash2 className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">Delete</span>
              </button>

              <button
                onClick={handleRestoreDefaults}
                disabled={isRestoringDefaults}
                className="flex items-center gap-1 px-2.5 py-1 bg-slate-800 hover:bg-slate-700 text-slate-300 font-semibold rounded-lg text-xs transition disabled:opacity-50"
                title="Restore Default Starter Templates"
              >
                <span>{isRestoringDefaults ? "Restoring..." : "🔄 Restore Templates"}</span>
              </button>
            </div>
          </div>

          {/* Name & Target Mode */}
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <input
              type="text"
              value={strategyName}
              onChange={(e) => setStrategyName(e.target.value)}
              placeholder="Strategy Name"
              className="sm:col-span-2 bg-slate-900 border border-slate-800 text-slate-100 text-xs rounded-lg px-3 py-1.5 focus:outline-none focus:border-blue-500"
            />
            <select
              value={targetMode}
              onChange={(e) => setTargetMode(e.target.value)}
              className="bg-slate-900 border border-slate-800 text-slate-200 text-xs rounded-lg px-2.5 py-1.5"
            >
              <option value="BOTH">BOTH (Scalp & Swing)</option>
              <option value="SCALP">SCALP</option>
              <option value="SWING">SWING</option>
            </select>
          </div>

          {/* Code Editor Area */}
          <div className="flex-1 min-h-[340px] relative">
            <textarea
              value={strategyCode}
              onChange={(e) => {
                setStrategyCode(e.target.value);
                setValidationResult(null);
              }}
              spellCheck={false}
              className="w-full h-full min-h-[340px] bg-[#0A0D13] text-emerald-300 font-mono text-xs p-3.5 rounded-lg border border-slate-800 focus:outline-none focus:border-blue-500/80 resize-none leading-relaxed"
            />
          </div>

          {/* Actions & AST Feedback */}
          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <div className="flex items-center gap-2">
              <button
                disabled={isValidating}
                onClick={handleValidateAST}
                className="flex items-center gap-1.5 px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-200 font-bold rounded-lg text-xs border border-slate-700 transition"
              >
                <ShieldCheck className="w-4 h-4 text-emerald-400" />
                <span>{isValidating ? "Validating..." : "Validate AST"}</span>
              </button>
              <button
                onClick={handleSaveStrategy}
                className="flex items-center gap-1.5 px-3 py-1.5 bg-blue-600 hover:bg-blue-500 text-white font-bold rounded-lg text-xs shadow transition"
              >
                <Save className="w-4 h-4" />
                <span>Save Strategy</span>
              </button>
            </div>

            {validationResult && (
              <div
                className={`flex items-center gap-1.5 px-2.5 py-1 rounded text-xs font-semibold ${
                  validationResult.valid
                    ? "bg-emerald-950/80 text-emerald-400 border border-emerald-800"
                    : "bg-red-950/80 text-red-400 border border-red-800"
                }`}
              >
                {validationResult.valid ? (
                  <CheckCircle2 className="w-3.5 h-3.5" />
                ) : (
                  <AlertCircle className="w-3.5 h-3.5" />
                )}
                <span>{validationResult.message}</span>
              </div>
            )}
          </div>

          {/* Sandbox Backtest Controls (Real MT5 / Cached History Only) */}
          <div className="pt-2 border-t border-slate-800/80 space-y-2">
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-1.5 text-xs font-mono">
              <select
                value={backtestSymbol}
                onChange={(e) => setBacktestSymbol(e.target.value)}
                aria-label="Backtest Symbol"
                className="bg-slate-900 border border-slate-800 text-slate-200 rounded-lg px-2 py-1.5"
              >
                {INSTRUMENTS.map((inst) => (
                  <option key={inst.symbol} value={inst.symbol}>
                    {inst.symbol}
                  </option>
                ))}
              </select>
              <select
                value={backtestTf}
                onChange={(e) => setBacktestTf(e.target.value)}
                aria-label="Backtest Timeframe"
                className="bg-slate-900 border border-slate-800 text-slate-200 rounded-lg px-2 py-1.5"
              >
                <option value="M5">M5</option>
                <option value="M15">M15</option>
                <option value="H1">H1</option>
                <option value="H4">H4</option>
              </select>
              <select
                value={combineMode}
                onChange={(e) => setCombineMode(e.target.value)}
                aria-label="Backtest Combine Mode"
                className="bg-slate-900 border border-slate-800 text-slate-200 rounded-lg px-2 py-1.5"
              >
                <option value="STRATEGY_ONLY">Strategy Only</option>
                <option value="STRATEGY_AS_TRIGGER">Strategy + AI Gates</option>
                <option value="STRATEGY_AS_FILTER">Strategy as Filter</option>
                <option value="AI_RULES_ONLY">AI Rules Only</option>
              </select>
              <input
                type="number"
                min={100}
                max={5000}
                step={50}
                value={barsCount}
                onChange={(e) => setBarsCount(Math.max(100, Math.min(5000, parseInt(e.target.value, 10) || 500)))}
                title="Number of real historical bars to backtest"
                className="bg-slate-900 border border-slate-800 text-slate-200 rounded-lg px-2 py-1.5 text-center"
              />
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <button
                disabled={isRunningBacktest}
                onClick={handleRunBacktest}
                className="flex-1 flex items-center justify-center gap-1.5 px-3 py-1.5 bg-emerald-600 hover:bg-emerald-500 text-slate-950 font-bold rounded-lg text-xs shadow transition disabled:opacity-50"
              >
                <Play className="w-3.5 h-3.5" />
                <span>{isRunningBacktest ? "Running Backtest..." : "Run Backtest"}</span>
              </button>
              {backtestResult && (
                <button
                  onClick={() => setShowSaveModal(true)}
                  className="flex items-center gap-1.5 px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-cyan-300 border border-cyan-700/60 font-bold rounded-lg text-xs transition"
                >
                  <BookmarkPlus className="w-3.5 h-3.5" />
                  <span>Save Snapshot</span>
                </button>
              )}
            </div>
          </div>
        </div>

        {/* Right: Autonomous AI Strategy Lab (7 cols) — Replaces legacy $100 Strategy Tester */}
        <div className="lg:col-span-7">
          <AIResearchPanel onLifecycleChanged={fetchSavedVault} />
        </div>
      </div>

      {/* Sandbox Backtest KPI Summary Card */}
      {backtestResult && (
        <div className="bg-[#121824] border border-slate-800 rounded-xl p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-2">
            <div className="flex items-center gap-2">
              <BarChart2 className="w-4 h-4 text-emerald-400" />
              <h3 className="font-bold text-white text-xs uppercase tracking-wider font-mono">
                Sandbox Backtest Result · {backtestResult.symbol} {backtestResult.timeframe} ({backtestResult.combine_mode || combineMode})
              </h3>
              {Number(backtestResult.total_trades ?? 0) < 100 && (
                <span className="px-1.5 py-0.5 rounded bg-amber-950/70 border border-amber-700/60 text-amber-300 text-[9px] font-mono font-bold">
                  INSUFFICIENT EVIDENCE ({backtestResult.total_trades ?? 0}/100t)
                </span>
              )}
            </div>
            <span className="text-[10px] font-mono text-slate-400">
              {backtestResult.replay_mode_label || "deterministic"} · {backtestResult.bars_tested ?? barsCount} real bars
            </span>
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-2 font-mono text-xs">
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <div className="text-[9px] text-slate-500 uppercase">Net PnL</div>
              <div className={`font-bold ${Number(backtestResult.net_pnl_usd || 0) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                {fmtUsd(backtestResult.net_pnl_usd, true)}
              </div>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <div className="text-[9px] text-slate-500 uppercase">Net ROI</div>
              <div className={`font-bold ${Number(backtestResult.net_roi_pct || 0) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                {fmtPct(backtestResult.net_roi_pct, true)}
              </div>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <div className="text-[9px] text-slate-500 uppercase">Trades</div>
              <div className="font-bold text-white">{backtestResult.total_trades ?? 0}</div>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <div className="text-[9px] text-slate-500 uppercase">Win Rate</div>
              <div className="font-bold text-slate-200">{fmtPct(backtestResult.win_rate_pct)}</div>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <div className="text-[9px] text-slate-500 uppercase">Profit Factor</div>
              <div className="font-bold text-cyan-300">
                {fmtPf(backtestResult.profit_factor, Number(backtestResult.total_trades ?? 0))}
              </div>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <div className="text-[9px] text-slate-500 uppercase">Expectancy</div>
              <div className={`font-bold ${Number(backtestResult.expectancy_r || 0) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                {Number(backtestResult.expectancy_r || 0) >= 0 ? "+" : ""}
                {Number(backtestResult.expectancy_r || 0).toFixed(3)}R
              </div>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <div className="text-[9px] text-slate-500 uppercase">Max DD</div>
              <div className="font-bold text-rose-400">{fmtPct(backtestResult.max_dd_pct)}</div>
            </div>
          </div>

          {(!backtestResult.trades || backtestResult.trades.length === 0) && (
            <div className="text-[11px] font-mono text-slate-400 bg-slate-950/60 border border-slate-800/80 rounded-lg p-2.5 text-center">
              0 trades triggered on {backtestResult.symbol} {backtestResult.timeframe} across the tested real bars.
            </div>
          )}
        </div>
      )}

      {/* Trade-by-Trade Backtest Log Table */}
      {backtestResult?.trades && backtestResult.trades.length > 0 && (
        <div className="bg-[#121824] border border-slate-800 rounded-xl p-4 space-y-2">
          <div className="flex items-center justify-between border-b border-slate-800 pb-2">
            <h3 className="font-bold text-white text-xs uppercase tracking-wider">
              Backtest Trade Log ({backtestResult.trades.length} Executions · {backtestResult.replay_mode_label || "deterministic"})
            </h3>
            <span className="text-[11px] font-mono text-slate-400">
              Avg Hold: {backtestResult.avg_hold_minutes ?? 0}m · Expectancy: {backtestResult.expectancy_r ?? 0}R
            </span>
          </div>
          <div className="overflow-x-auto max-h-64 overflow-y-auto">
            <table className="w-full text-left text-[11px] font-mono text-slate-300">
              <thead className="bg-slate-900/90 text-[10px] text-slate-400 uppercase sticky top-0">
                <tr>
                  <th className="py-1.5 px-2">#</th>
                  <th className="py-1.5 px-2">Dir</th>
                  <th className="py-1.5 px-2">Lots</th>
                  <th className="py-1.5 px-2">Entry</th>
                  <th className="py-1.5 px-2">Exit</th>
                  <th className="py-1.5 px-2">R-Mult</th>
                  <th className="py-1.5 px-2">Hold</th>
                  <th className="py-1.5 px-2">Reason</th>
                  <th className="py-1.5 px-2 text-right">Net PnL</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60">
                {backtestResult.trades.map((tr: any) => (
                  <tr key={tr.trade_id} className="hover:bg-slate-900/40">
                    <td className="py-1.5 px-2 text-slate-500">{tr.trade_id}</td>
                    <td className={`py-1.5 px-2 font-bold ${tr.direction === "BUY" ? "text-emerald-400" : "text-rose-400"}`}>
                      {tr.direction}
                    </td>
                    <td className="py-1.5 px-2">{tr.lots}</td>
                    <td className="py-1.5 px-2">{tr.entry_price}</td>
                    <td className="py-1.5 px-2">{tr.exit_price}</td>
                    <td className={`py-1.5 px-2 ${tr.r_multiple >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                      {tr.r_multiple}R
                    </td>
                    <td className="py-1.5 px-2 text-slate-400">{tr.hold_minutes ?? 0}m</td>
                    <td className="py-1.5 px-2 text-slate-300">{tr.exit_reason}</td>
                    <td className={`py-1.5 px-2 text-right font-bold ${tr.net_pnl >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                      {fmtUsd(tr.net_pnl, true)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Apply-to-Live Confirmation Modal */}
      {showApplyConfirm && backtestResult && (
        <div className="fixed inset-0 bg-black/80 backdrop-blur-xs flex items-center justify-center z-50 p-4">
          <div className="bg-[#121824] border border-emerald-700/70 rounded-xl max-w-md w-full p-4 space-y-3">
            <h4 className="font-bold text-white text-sm flex items-center gap-2">
              <Zap className="w-4 h-4 text-emerald-400" />
              <span>Confirm Apply Strategy to Live Bot</span>
            </h4>
            <div className="text-xs text-slate-300 space-y-2">
              <p>
                Assign <strong className="text-white">{strategyName}</strong> to{" "}
                <strong className="text-blue-400 font-mono">{backtestSymbol}</strong> after reviewing empirical backtest metrics:
              </p>
              <div className="grid grid-cols-3 gap-2 bg-slate-950 p-2 rounded-lg font-mono text-[11px]">
                <div>Net: <span className={backtestResult.net_pnl_usd >= 0 ? "text-emerald-400" : "text-rose-400"}>{fmtUsd(backtestResult.net_pnl_usd, true)}</span></div>
                <div>PF: <span className="text-blue-300">{backtestResult.profit_factor}</span></div>
                <div>DD: <span className="text-rose-400">{fmtPct(backtestResult.max_dd_pct)}</span></div>
              </div>
              <div className="flex items-center gap-2 pt-1">
                <span className="text-slate-400">Bot Slot:</span>
                <button
                  onClick={() => setApplySlot("SCALP")}
                  className={`px-2.5 py-1 rounded text-xs font-bold ${applySlot === "SCALP" ? "bg-amber-600 text-white" : "bg-slate-800 text-slate-300"}`}
                >
                  SCALP
                </button>
                <button
                  onClick={() => setApplySlot("SWING")}
                  className={`px-2.5 py-1 rounded text-xs font-bold ${applySlot === "SWING" ? "bg-purple-600 text-white" : "bg-slate-800 text-slate-300"}`}
                >
                  SWING
                </button>
              </div>
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t border-slate-800">
              <button
                onClick={() => setShowApplyConfirm(false)}
                className="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg text-xs font-semibold"
              >
                Cancel
              </button>
              <button
                disabled={isApplyingLive}
                onClick={handleConfirmApplyToLive}
                className="px-4 py-1.5 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-xs font-bold"
              >
                {isApplyingLive ? "Applying..." : "Confirm & Assign"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Save Snapshot Modal */}
      {showSaveModal && (
        <div className="fixed inset-0 bg-black/80 backdrop-blur-xs flex items-center justify-center z-50 p-4">
          <div className="bg-[#121824] border border-slate-800 rounded-xl max-w-md w-full p-4 space-y-3">
            <div className="flex justify-between items-center border-b border-slate-800 pb-2">
              <h4 className="font-bold text-white text-sm flex items-center gap-2">
                <BookmarkPlus className="w-4 h-4 text-blue-400" />
                <span>Save Strategy + PnL Snapshot</span>
              </h4>
              <button
                onClick={() => setShowSaveModal(false)}
                className="text-slate-400 hover:text-white text-xs"
              >
                ✕
              </button>
            </div>

            <div className="space-y-2 text-xs">
              <label className="text-slate-400 block">Custom Benchmark Label</label>
              <input
                type="text"
                value={snapshotLabel}
                onChange={(e) => setSnapshotLabel(e.target.value)}
                placeholder="e.g. Gold Liquidity Sweep M15 (+42.5%)"
                className="w-full bg-slate-900 border border-slate-800 text-slate-100 rounded-lg px-3 py-1.5"
              />
              <div className="text-[11px] text-slate-400">
                This bookmarks the current code, parameters, and backtest PnL metrics into your MySQL Leaderboard table.
              </div>
            </div>

            <div className="flex justify-end gap-2 pt-2 border-t border-slate-800">
              <button
                onClick={() => setShowSaveModal(false)}
                className="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg text-xs font-semibold"
              >
                Cancel
              </button>
              <button
                disabled={isSavingSnapshot}
                onClick={handleSaveSnapshot}
                className="px-4 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-xs font-bold shadow"
              >
                {isSavingSnapshot ? "Saving..." : "Save to Vault"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Delete Strategy Confirmation Modal */}
      {showDeleteConfirm && (
        <div className="fixed inset-0 bg-black/80 backdrop-blur-xs flex items-center justify-center z-50 p-4">
          <div className="bg-[#121824] border border-red-800/80 rounded-xl max-w-sm w-full p-4 space-y-3">
            <h4 className="font-bold text-white text-sm flex items-center gap-2 text-red-400">
              <Trash2 className="w-4 h-4" />
              <span>Confirm Strategy Deletion</span>
            </h4>
            <p className="text-xs text-slate-300">
              Are you sure you want to delete strategy <strong className="text-white font-mono">"{strategyName}"</strong>? This will unassign it from active pair bots and unlink historical backtest runs.
            </p>
            <div className="flex justify-end gap-2 pt-2 border-t border-slate-800">
              <button
                onClick={() => setShowDeleteConfirm(false)}
                className="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg text-xs font-semibold"
              >
                Cancel
              </button>
              <button
                disabled={isDeletingStrategy}
                onClick={handleDeleteStrategy}
                className="px-4 py-1.5 bg-red-600 hover:bg-red-500 text-white rounded-lg text-xs font-bold shadow"
              >
                {isDeletingStrategy ? "Deleting..." : "Yes, Delete Strategy"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Bottom Section: Unified Saved Strategies List (Merged Saved Strategies + Backtest Snapshots) */}
      <div className="bg-[#121824] border border-slate-800 rounded-xl p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-3">
          <div className="flex items-center gap-2">
            <Trophy className="w-5 h-5 text-amber-400" />
            <div>
              <h3 className="font-bold text-white text-sm">
                SAVED STRATEGIES ({savedStrategiesList.length + savedVault.length})
              </h3>
              <p className="text-[11px] text-slate-400">
                Single merged list of saved strategies &amp; backtest snapshots. Only ≥100-trade factory-validated candidates can be sent to SHADOW (LIVE strictly via manual approval gate).
              </p>
            </div>
          </div>
          <button
            onClick={fetchSavedVault}
            className="px-2.5 py-1 bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs font-semibold rounded-lg transition"
          >
            Refresh List
          </button>
        </div>

        {savedStrategiesList.length === 0 && savedVault.length === 0 ? (
          <div className="text-slate-500 text-xs py-8 text-center">
            No saved strategies or snapshots yet. Run trials in AI Auto-Research above — validated combinations with ≥100 trades can be promoted to SHADOW via PromotionManager.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs text-slate-300">
              <thead className="bg-slate-900/80 text-[10px] text-slate-400 uppercase font-mono border-b border-slate-800">
                <tr>
                  <th className="py-2 px-3">Evidence / Rank</th>
                  <th className="py-2 px-3">Strategy</th>
                  <th className="py-2 px-3">Scope / TF</th>
                  <th className="py-2 px-3">Lifecycle</th>
                  <th className="py-2 px-3">Net PnL</th>
                  <th className="py-2 px-3">Win Rate</th>
                  <th className="py-2 px-3">P.Factor</th>
                  <th className="py-2 px-3">Max DD</th>
                  <th className="py-2 px-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono text-[11px]">
                {savedStrategiesList.map((item) => {
                  const isPositive = (item.tested_net_pnl || 0) >= 0;
                  const sampleTrades = Number(item.sample_trades_count ?? 0);
                  const insuff = Boolean(item.insufficient_evidence) || sampleTrades < 100;
                  const lifecycleStage = item.lifecycle_stage ? String(item.lifecycle_stage).toUpperCase() : null;
                  const isVerifiedLive = lifecycleStage === "LIVE" || lifecycleStage === "LIVE_SMALL";
                  const canSendToShadow = !insuff && Boolean(item.can_promote);
                  return (
                    <tr key={`ss-${item.id}`} className="hover:bg-slate-900/40 transition">
                      <td className="py-2.5 px-3">
                        {insuff ? (
                          <span className="px-1.5 py-0.5 rounded bg-amber-950/60 border border-amber-700/60 text-amber-300 text-[9px] font-bold">
                            INSUFFICIENT ({sampleTrades}/100)
                          </span>
                        ) : (
                          <span className="font-bold text-cyan-300">#{item.rank ?? "-"} · {sampleTrades}t</span>
                        )}
                      </td>
                      <td className="py-2.5 px-3 font-sans">
                        <div className="font-bold text-white max-w-[220px] truncate" title={item.name}>
                          {item.name}
                        </div>
                        <span className="text-[9px] font-mono text-slate-500">Saved Strategy · {item.mode}</span>
                      </td>
                      <td className="py-2.5 px-3 text-[10px] text-slate-300">
                        <span className="text-blue-400 font-bold">
                          {Array.isArray(item.symbols) && item.symbols.length > 0 ? item.symbols.slice(0, 2).join(", ") : "MULTI"}
                        </span>{" "}
                        · {item.planning_tf}→{item.execution_tf}
                      </td>
                      <td className="py-2.5 px-3">
                        {isVerifiedLive ? (
                          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 bg-emerald-950/80 border border-emerald-700/80 text-emerald-300 text-[9px] font-bold rounded">
                            <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse" />
                            {lifecycleStage}
                          </span>
                        ) : lifecycleStage ? (
                          <span className="px-1.5 py-0.5 bg-slate-900 border border-slate-700 text-cyan-300 text-[9px] font-bold rounded">
                            {lifecycleStage}
                          </span>
                        ) : (
                          <span className="text-slate-600 text-[9px]">UNVALIDATED</span>
                        )}
                      </td>
                      <td className={`py-2.5 px-3 font-bold ${isPositive ? "text-emerald-400" : "text-rose-400"}`}>
                        {fmtUsd(item.tested_net_pnl, true)}
                      </td>
                      <td className="py-2.5 px-3 text-slate-200">{fmtPct(item.win_rate_pct)}</td>
                      <td className="py-2.5 px-3 text-cyan-300">{fmtPf(item.profit_factor, sampleTrades)}</td>
                      <td className="py-2.5 px-3 text-rose-400">{fmtPct(item.max_drawdown_pct)}</td>
                      <td className="py-2.5 px-3 text-right space-x-1 font-sans whitespace-nowrap">
                        <button
                          onClick={() => handleSendToShadow(item)}
                          disabled={deployingId === item.id || !canSendToShadow}
                          title={
                            insuff
                              ? "Blocked: requires >= 100 validated trades"
                              : !item.combination_id
                              ? "Run through Strategy Factory first"
                              : "Promote to signal-only SHADOW via PromotionManager"
                          }
                          className="px-2 py-0.5 bg-cyan-700 hover:bg-cyan-600 text-white text-[10px] font-bold rounded disabled:opacity-35 disabled:cursor-not-allowed inline-flex items-center gap-1"
                        >
                          <ShieldCheck className="w-3 h-3" />
                          <span>{deployingId === item.id ? "Sending..." : "Send to SHADOW"}</span>
                        </button>
                        <button
                          onClick={() => handleLoadVaultStrategy(item)}
                          className="px-2 py-0.5 bg-slate-800 hover:bg-slate-700 text-slate-200 text-[10px] font-bold rounded"
                        >
                          Load
                        </button>
                        <button
                          onClick={() => handleDeleteSavedStrategy(item.id)}
                          className="p-1 hover:text-rose-400 text-slate-500 transition inline-flex items-center"
                          title="Delete Strategy"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </td>
                    </tr>
                  );
                })}

                {savedVault.map((item) => {
                  const isPositive = item.net_pnl_usd >= 0;
                  const tradesN = Number(item.total_trades ?? 0);
                  const insuff = Boolean(item.insufficient_evidence) || tradesN < 100;
                  return (
                    <tr key={`sv-${item.id}`} className="hover:bg-slate-900/40 transition">
                      <td className="py-2.5 px-3">
                        {insuff ? (
                          <span className="px-1.5 py-0.5 rounded bg-amber-950/60 border border-amber-700/60 text-amber-300 text-[9px] font-bold">
                            INSUFFICIENT ({tradesN}/100)
                          </span>
                        ) : (
                          <span className="font-bold text-slate-300">#{item.rank ?? "-"} · {tradesN}t</span>
                        )}
                      </td>
                      <td className="py-2.5 px-3 font-sans">
                        <div className="font-bold text-white max-w-[220px] truncate" title={item.custom_label}>
                          {item.custom_label}
                        </div>
                        <span className="text-[9px] font-mono text-slate-500">Backtest Snapshot · {item.test_mode}</span>
                      </td>
                      <td className="py-2.5 px-3 text-[10px]">
                        <span className="font-bold text-blue-400">{item.symbol}</span> · {item.timeframe}
                      </td>
                      <td className="py-2.5 px-3">
                        <span className="px-1.5 py-0.5 bg-slate-900 border border-slate-800 text-slate-400 text-[9px] rounded">
                          SNAPSHOT
                        </span>
                      </td>
                      <td className={`py-2.5 px-3 font-bold ${isPositive ? "text-emerald-400" : "text-rose-400"}`}>
                        {fmtUsd(item.net_pnl_usd, true)}
                      </td>
                      <td className="py-2.5 px-3 text-slate-200">{fmtPct(item.win_rate_pct)}</td>
                      <td className="py-2.5 px-3 text-blue-300">{fmtPf(item.profit_factor, tradesN)}</td>
                      <td className="py-2.5 px-3 text-rose-400">{fmtPct(item.max_dd_pct)}</td>
                      <td className="py-2.5 px-3 text-right space-x-1 font-sans whitespace-nowrap">
                        <button
                          onClick={() => handleLoadVaultCode(item)}
                          className="px-2 py-0.5 bg-slate-800 hover:bg-slate-700 text-slate-200 text-[10px] font-bold rounded"
                        >
                          Load
                        </button>
                        <button
                          onClick={() => handleDeleteVaultItem(item.id)}
                          className="p-1 hover:text-rose-400 text-slate-500 transition inline-flex items-center"
                          title="Delete Snapshot"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
      </>
      )}
    </div>
  );
};
