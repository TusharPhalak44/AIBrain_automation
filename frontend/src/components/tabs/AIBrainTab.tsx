import React, { useState, useEffect, useCallback, useMemo } from "react";
import {
  Brain,
  Zap,
  Sliders,
  AlertTriangle,
  Clock,
  ShieldCheck,
  CheckCircle,
  XCircle,
  BookOpen,
  RefreshCw,
  Target,
  Compass,
  TrendingUp,
  TrendingDown,
  Crosshair,
  ArrowUpRight,
  ArrowDownRight,
  Send,
  Trash2,
  Database,
  Layers,
  Check,
  Code,
  Eye,
  EyeOff,
  Bell,
  Save,
  Filter,
  Columns,
  Activity,
  Percent,
  Play,
  X,
  FileCode,
  Sparkles,
  Copy,
  CheckCircle2,
} from "lucide-react";
import { fmtPct, fmtConfidence, safeArr, safeStr, fmtUsd } from "../../utils/format";
import { PairSchedule } from "../../hooks/useLiveStore";
import { INSTRUMENTS, getInstrument, isMarketOpen, formatSymbolPrice } from "../../constants/instruments";
import { api } from "../../services/api";
import { useToast } from "../Toast";
import { PnlEpochBar } from "../common/PnlEpochBar";

interface AIBrainTabProps {
  selectedSymbol: string;
  pairSchedules: Record<string, PairSchedule>;
  openPositionsCount?: number;
  openSymbols?: string[];
  liveEquity?: number;
}

interface CacheStatus {
  health_badge: string;
  is_purge_due: boolean;
  auto_daily_enabled: boolean;
  daily_purge_hour_utc: number;
  daily_purge_minute_utc: number;
  last_cleared_at_ist: string;
  next_scheduled_at_ist: string;
  seconds_until_next_purge: number;
  cached_entries_count: number;
  estimated_size_kb: number;
  last_purge_summary: any;
}

interface ScannerConfig {
  global_scan_interval_sec: number;
  scalp_planning_tf: string;
  scalp_execution_tf: string;
  swing_planning_tf: string;
  swing_execution_tf: string;
  pairs: string[];
}

type BrainSubTab = "RADAR" | "RULES" | "STRATEGY" | "HYGIENE";

export const AIBrainTab: React.FC<AIBrainTabProps> = ({
  selectedSymbol,
  pairSchedules,
  openPositionsCount = 0,
  openSymbols = [],
  liveEquity = 0,
}) => {
  // Live Radar & Execution workspace (rules, Telegram config and cache hygiene live in their own workspaces)
  const [activeSubTab] = useState<BrainSubTab>("RADAR");

  const [newsData, setNewsData] = useState<any>({ events: [], blackout_check: null });
  const [isScanning, setIsScanning] = useState(false);
  const [waitReasons, setWaitReasons] = useState<any>(null);

  // Radar Setups & Segmentation
  const [upcomingData, setUpcomingData] = useState<any>({
    actionable_setups: [],
    watchlist_radar: [],
    scalp_setups: [],
    swing_setups: [],
  });
  const [monitorEvents, setMonitorEvents] = useState<any[]>([]);
  const [radarSubView, setRadarSubView] = useState<"ALL" | "SCALP" | "SWING" | "ACTIONABLE">("ALL");
  const [splitView, setSplitView] = useState<boolean>(false);

  // Asset Class Filter
  const [assetClassFilter, setAssetClassFilter] = useState<"ALL" | "FOREX" | "COMMODITIES" | "CRYPTO">("ALL");

  // Scanner & Timeframe Planning Config
  const [scannerConfig, setScannerConfig] = useState<ScannerConfig>({
    global_scan_interval_sec: 300,
    scalp_planning_tf: "M15",
    scalp_execution_tf: "M5",
    swing_planning_tf: "H4",
    swing_execution_tf: "H1",
    pairs: [],
  });
  const [selectedInterval, setSelectedInterval] = useState<number>(300);
  const [isSavingConfig, setIsSavingConfig] = useState(false);

  // Institutional Prompt Preview Modal / Inspector
  const [promptModalOpen, setPromptModalOpen] = useState(false);
  const [promptPreviewText, setPromptPreviewText] = useState<string>("");
  const [promptDailyTokens, setPromptDailyTokens] = useState<Record<string, any>>({});
  const [promptLoading, setPromptLoading] = useState(false);
  const [copiedPrompt, setCopiedPrompt] = useState(false);

  const toast = useToast();

  const handleSendTelegramAlert = async (item: any) => {
    try {
      await api.telegram.sendTestPreview({
        template_type: "SETUP",
        symbol: item.symbol,
      });
      toast.success("Radar Alert Sent", `Dispatched setup alert for ${item.symbol} to Telegram.`);
    } catch (e: any) {
      toast.error("Alert Failed", e.message || String(e));
    }
  };

  const fetchScannerConfig = useCallback(async () => {
    try {
      const res = await api.ai.getScannerConfig();
      if (res) {
        setScannerConfig(res);
        if (res.global_scan_interval_sec) {
          setSelectedInterval(res.global_scan_interval_sec);
        }
      }
    } catch (e) {
      console.debug("Failed to fetch scanner config:", e);
    }
  }, []);

  const fetchBrainData = useCallback(async () => {
    try {
      const [newsPayload, upcomingPayload, monPayload, waitPayload] = await Promise.all([
        api.ai.getNews(selectedSymbol),
        api.ai.getUpcomingSetups(),
        api.ai.getPositionMonitorEvents().catch(() => ({ events: [] })),
        api.ai.getWaitReasons(24).catch(() => null),
      ]);

      setNewsData(newsPayload || { events: [], blackout_check: null });
      setUpcomingData(upcomingPayload || { actionable_setups: [], watchlist_radar: [] });
      setMonitorEvents(safeArr(monPayload?.events));
      setWaitReasons(waitPayload);
      await fetchScannerConfig();
    } catch (e: any) {
      console.error("Failed to fetch AI supervisor data:", e);
    }
  }, [selectedSymbol, fetchScannerConfig]);

  useEffect(() => {
    fetchBrainData();

    // 4-second live radar refresh for distance points and price updates
    const radarTimer = window.setInterval(async () => {
      try {
        const [up, mon] = await Promise.all([
          api.ai.getUpcomingSetups(),
          api.ai.getPositionMonitorEvents().catch(() => null),
        ]);
        if (up) setUpcomingData(up);
        if (mon?.events) setMonitorEvents(safeArr(mon.events));
      } catch (e) {
        // silent background polling
      }
    }, 4000);

    return () => clearInterval(radarTimer);
  }, [fetchBrainData]);

  const handleScanSpecificPair = async (sym: string) => {
    setIsScanning(true);
    try {
      const res = await api.ai.scanPair(sym);
      toast.success("Scan Complete", res.message || `${sym} scanned by Gemini Supervisor.`);
      await fetchBrainData();
    } catch (e: any) {
      toast.error("Pair Scan Failed", e.message || String(e));
    } finally {
      setIsScanning(false);
    }
  };

  const handleScanAll = async () => {
    setIsScanning(true);
    try {
      const res = await api.ai.scanAll();
      toast.success("All Pairs Scanned", res.message || "Cross-pair supervisory scan completed.");
      await fetchBrainData();
    } catch (e: any) {
      toast.error("Scan All Failed", e.message || String(e));
    } finally {
      setIsScanning(false);
    }
  };

  // Scanner & Timeframe Actions
  const handleSaveScannerConfig = async () => {
    setIsSavingConfig(true);
    try {
      await api.ai.updateScannerConfig({
        global_scan_interval_sec: selectedInterval,
        scalp_planning_tf: scannerConfig.scalp_planning_tf,
        scalp_execution_tf: scannerConfig.scalp_execution_tf,
        swing_planning_tf: scannerConfig.swing_planning_tf,
        swing_execution_tf: scannerConfig.swing_execution_tf,
      });
      toast.success(
        "Scanner Configuration Saved",
        `Cadence set to ${selectedInterval}s. Timeframes persisted.`
      );
    } catch (e: any) {
      toast.error("Save Failed", e.message || String(e));
    } finally {
      setIsSavingConfig(false);
    }
  };

  const handleOpenPromptModal = async () => {
    setPromptModalOpen(true);
    setPromptLoading(true);
    try {
      const res = await api.ai.getPromptPreview(selectedSymbol);
      setPromptPreviewText(
        res?.rendered_prompt || res?.prompt_template || res?.system_prompt || "No prompt preview available."
      );
      setPromptDailyTokens(res?.daily_tokens_by_model || {});
    } catch (e: any) {
      setPromptPreviewText("Failed to load prompt preview: " + (e.message || String(e)));
    } finally {
      setPromptLoading(false);
    }
  };

  const handleCopyPrompt = () => {
    if (promptPreviewText) {
      navigator.clipboard.writeText(promptPreviewText);
      setCopiedPrompt(true);
      setTimeout(() => setCopiedPrompt(false), 2000);
      toast.info("Prompt Copied", "5-Gate System Prompt copied to clipboard.");
    }
  };

  const isBlackout = newsData?.blackout_check?.is_blackout;

  // Filter watchlist items by asset class
  const filteredWatchlist = (upcomingData?.watchlist_radar || []).filter((item: any) => {
    if (assetClassFilter === "ALL") return true;
    return item.asset_class?.toUpperCase() === assetClassFilter;
  });

  const scalpSetups = filteredWatchlist.filter(
    (item: any) => (item.trade_style || item.setup_mode) === "SCALP"
  );
  const swingSetups = filteredWatchlist.filter(
    (item: any) => (item.trade_style || item.setup_mode) === "SWING"
  );

  const actionableLimits = upcomingData?.actionable_setups || [];

  return (
    <div className="space-y-4 font-sans max-w-7xl mx-auto pb-10">
      {/* =========================================================================
          TIER 1: LIVE RADAR & EXECUTION HEADER BAR (Prompt Inspector + Scan All)
          ========================================================================= */}
      <div className="bg-[#0b101b] border border-slate-800/80 rounded-2xl p-2 flex flex-wrap items-center justify-between gap-2 shadow-lg">
        <div className="flex items-center gap-2 px-2">
          <div className="flex items-center gap-2 px-3 py-1.5 rounded-xl bg-cyan-500/15 border border-cyan-500/30 text-cyan-300 text-xs font-mono font-bold">
            <Compass className="w-4 h-4" />
            <span>LIVE RADAR &amp; EXECUTION</span>
            <span className="px-1.5 py-0.2 rounded text-[10px] bg-slate-950 text-cyan-300 font-black">
              {upcomingData?.watchlist_radar?.length || 0}
            </span>
          </div>
          <button
            onClick={handleOpenPromptModal}
            className="flex items-center gap-1.5 px-3 py-1.5 bg-purple-900/40 hover:bg-purple-900/60 border border-purple-700/60 text-purple-200 text-xs font-mono font-bold rounded-xl transition"
            title="Inspect the 5-Gate Gemini Supervisor System Prompt"
          >
            <Sparkles className="w-3.5 h-3.5 text-purple-400" />
            <span>Prompt Inspector</span>
          </button>
        </div>

        {/* Global Quick Action: P&L Epoch Bar + Scan All Triggers */}
        <div className="flex flex-wrap items-center gap-2 px-2">
          <PnlEpochBar
            openPositionsCount={openPositionsCount}
            openSymbols={openSymbols}
            liveEquity={liveEquity}
            onResetComplete={fetchBrainData}
          />
          <button
            disabled={isScanning}
            onClick={handleScanAll}
            className="flex items-center gap-1.5 px-3 py-1.5 bg-cyan-600 hover:bg-cyan-500 active:bg-cyan-700 text-slate-950 font-mono font-bold text-xs rounded-xl shadow-md transition disabled:opacity-50"
          >
            <Zap className={`w-3.5 h-3.5 ${isScanning ? "animate-spin" : ""}`} />
            <span>{isScanning ? "Scanning 14 Pairs..." : "Scan All Pairs"}</span>
          </button>
        </div>
      </div>

      {/* =========================================================================
          LIVE RADAR & ACTIVE SCANNER
          ========================================================================= */}
      {activeSubTab === "RADAR" && (
        <div className="space-y-4">
          {/* Top Banner: Tier-1 Macro News & Quick Scan Triggers */}
          <div className="bg-[#0f1623] border border-slate-800/80 rounded-2xl p-4 shadow-xl">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 pb-3">
              <div className="flex items-center gap-2">
                <Brain className="w-5 h-5 text-cyan-400" />
                <h3 className="font-bold text-white text-sm tracking-wide font-mono">
                  GEMINI SUPERVISORY RADAR: {selectedSymbol}
                </h3>
                {isBlackout ? (
                  <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40 animate-pulse font-mono">
                    HIGH-IMPACT NEWS BLACKOUT ACTIVE
                  </span>
                ) : (
                  <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/15 text-emerald-400 border border-emerald-500/30 font-mono">
                    AUTONOMOUS RADAR READY
                  </span>
                )}
              </div>

              {/* Quick Scan Triggers */}
              <div className="flex items-center gap-2">
                <button
                  disabled={isScanning}
                  onClick={() => handleScanSpecificPair(selectedSymbol)}
                  className="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs font-mono font-semibold rounded-lg border border-slate-700 transition flex items-center gap-1.5 disabled:opacity-50"
                >
                  <RefreshCw className={`w-3.5 h-3.5 text-cyan-400 ${isScanning ? "animate-spin" : ""}`} />
                  <span>Scan {selectedSymbol}</span>
                </button>
              </div>
            </div>

            {/* Macro Releases Horizon */}
            <div className="mt-3 flex flex-wrap items-center justify-between text-xs text-slate-400 gap-2 font-mono">
              <div className="flex items-center gap-2">
                <Clock className="w-4 h-4 text-slate-500" />
                <span>Next Release Horizon:</span>
                {newsData?.events?.length > 0 ? (
                  <span className="text-slate-200 font-semibold">
                    {newsData.events[0].title} ({newsData.events[0].currency}) - {newsData.events[0].impact} Impact
                  </span>
                ) : (
                  <span className="text-slate-500">No high-impact releases within ±30 min window.</span>
                )}
              </div>
              <div className="text-[11px] text-slate-500">
                14-Pair Packet Cadence: <strong className="text-cyan-400">{selectedInterval}s</strong>
              </div>
            </div>
          </div>

          {/* 14-Pair Universe Chips */}
          <div className="bg-[#0f1623] border border-slate-800/80 rounded-2xl p-3 shadow-md space-y-2">
            <div className="flex items-center justify-between text-xs">
              <div className="flex items-center gap-2 font-mono text-slate-400">
                <Target className="w-4 h-4 text-cyan-400" />
                <span className="font-bold text-white">14-PAIR UNIVERSE:</span>
              </div>

              {/* Asset Class Filter Pills */}
              <div className="flex items-center gap-1">
                {(["ALL", "FOREX", "COMMODITIES", "CRYPTO"] as const).map((cls) => (
                  <button
                    key={cls}
                    onClick={() => setAssetClassFilter(cls)}
                    className={`text-[10px] px-2.5 py-0.5 rounded-lg font-mono font-semibold transition ${
                      assetClassFilter === cls
                        ? "bg-cyan-500 text-slate-950 font-bold"
                        : "bg-slate-900 text-slate-400 hover:text-white"
                    }`}
                  >
                    {cls}
                  </button>
                ))}
              </div>
            </div>

            {/* Symbol Chips */}
            <div className="flex items-center gap-1.5 overflow-x-auto scrollbar-none py-1">
              {INSTRUMENTS.map((inst) => {
                const isSelected = selectedSymbol === inst.symbol;
                const openState = isMarketOpen(inst.symbol);

                return (
                  <button
                    key={inst.symbol}
                    onClick={() => handleScanSpecificPair(inst.symbol)}
                    className={`px-2.5 py-1 rounded-xl text-xs font-mono font-bold whitespace-nowrap transition flex items-center gap-1.5 ${
                      isSelected
                        ? "bg-cyan-500 text-slate-950 shadow-md"
                        : "bg-slate-900/90 text-slate-300 hover:bg-slate-800 border border-slate-800"
                    }`}
                  >
                    <span
                      className={`w-1.5 h-1.5 rounded-full ${
                        openState ? "bg-emerald-400" : "bg-slate-500"
                      }`}
                    />
                    <span>{inst.symbol}</span>
                    {inst.is24_7 && (
                      <span className="text-[8px] px-1 py-0.2 rounded bg-purple-950 text-purple-300 border border-purple-800">
                        24/7
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Why Gemini is not trading: first failed 5-gate audit on every non-EXECUTE scan (24h) */}
          {waitReasons && waitReasons.total_non_execute_scans > 0 ? (
            <div className="bg-[#0f1623] border border-slate-800/80 rounded-2xl p-4 shadow-xl space-y-2">
              <div className="flex items-center justify-between">
                <h3 className="font-bold text-white text-xs tracking-wide font-mono uppercase">
                  Why no entries (last {waitReasons.hours}h · {waitReasons.total_non_execute_scans} non-execute scans)
                </h3>
                <button
                  onClick={() => fetchBrainData()}
                  className="text-[10px] font-mono text-cyan-400 hover:text-cyan-300"
                >
                  Refresh
                </button>
              </div>
              <div className="flex flex-wrap gap-2">
                {safeArr(waitReasons.by_gate).map((g: any) => (
                  <div
                    key={g.gate}
                    title={g.example || ""}
                    className="px-2.5 py-1.5 rounded-lg border border-slate-700/70 bg-slate-900/60 text-[11px] font-mono"
                  >
                    <span className="text-amber-300 font-bold">
                      {String(g.gate).replace(/^GATE_(\d)_/, "Gate $1 · ").replace(/_/g, " ")}
                    </span>
                    <span className="text-slate-400"> · {g.count} ({g.pct}%)</span>
                  </div>
                ))}
              </div>
              <p className="text-[10px] text-slate-500">
                Hover a chip for Gemini&apos;s own reason. "ALL PASS" means every gate passed but the model still chose WAIT.
              </p>
            </div>
          ) : null}

          {/* Developing Radar Cards (Scalp vs Swing) */}
          <div className="bg-[#0f1623] border border-slate-800/80 rounded-2xl p-4 shadow-xl space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 pb-3">
              <div className="flex items-center gap-2">
                <Compass className="w-5 h-5 text-cyan-400" />
                <h3 className="font-bold text-white text-sm tracking-wide font-mono">
                  PRE-TRIGGER RADAR SETUPS (SCALP VS SWING)
                </h3>
              </div>

              <div className="flex items-center gap-2">
                {/* Segmented Sub-View */}
                <div className="flex bg-slate-900 p-0.5 rounded-lg border border-slate-800 text-[10px] font-mono">
                  {(["ALL", "SCALP", "SWING", "ACTIONABLE"] as const).map((view) => (
                    <button
                      key={view}
                      onClick={() => setRadarSubView(view)}
                      className={`px-2.5 py-1 rounded-md font-bold transition ${
                        radarSubView === view
                          ? "bg-cyan-500 text-slate-950"
                          : "text-slate-400 hover:text-white"
                      }`}
                    >
                      {view === "ALL"
                        ? `All (${filteredWatchlist.length})`
                        : view === "SCALP"
                        ? `⚡ Scalp (${scalpSetups.length})`
                        : view === "SWING"
                        ? `🌊 Swing (${swingSetups.length})`
                        : `Actionable (${actionableLimits.length})`}
                    </button>
                  ))}
                </div>

                {/* Split View Toggle */}
                <button
                  onClick={() => setSplitView((v) => !v)}
                  className={`hidden lg:flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-mono font-semibold border transition ${
                    splitView
                      ? "bg-cyan-950 text-cyan-300 border-cyan-800"
                      : "bg-slate-900 text-slate-400 border-slate-800 hover:text-white"
                  }`}
                >
                  <Columns className="w-3.5 h-3.5" />
                  <span>{splitView ? "Side-by-Side" : "Stacked"}</span>
                </button>
              </div>
            </div>

            {/* Actionable Limits Section (if any) */}
            {actionableLimits.length > 0 && (radarSubView === "ALL" || radarSubView === "ACTIONABLE") && (
              <div className="space-y-2">
                <div className="text-xs font-bold text-amber-400 font-mono uppercase tracking-wider flex items-center gap-1.5">
                  <AlertTriangle className="w-4 h-4" />
                  <span>Actionable Limit Approvals ({actionableLimits.length})</span>
                </div>
                <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
                  {actionableLimits.map((item: any, idx: number) => {
                    const isBuy = item.direction === "BUY";
                    const entryVal = item.planned_entry ?? item.entry_price;
                    const slVal = item.planned_sl ?? item.sl;
                    const tp2Val = item.planned_tp2 ?? item.tp2;
                    return (
                      <div
                        key={item.id || idx}
                        className="p-3 bg-amber-950/20 border border-amber-500/40 rounded-xl space-y-2 font-mono text-xs"
                      >
                        <div className="flex justify-between items-center gap-2">
                          <div className="flex items-center gap-1.5">
                            <span className="font-bold text-white">{item.symbol}</span>
                            {item.direction && (
                              <span
                                className={`text-[9px] font-bold px-1.5 py-0.5 rounded ${
                                  isBuy
                                    ? "bg-emerald-950 text-emerald-300 border border-emerald-700/60"
                                    : "bg-rose-950 text-rose-300 border border-rose-700/60"
                                }`}
                              >
                                {item.direction}
                              </span>
                            )}
                          </div>
                          <span className="text-[10px] text-amber-300 font-bold px-1.5 py-0.5 rounded bg-amber-900/40">
                            {item.setup_mode || item.mode || "SCALP"}
                          </span>
                        </div>

                        <div className="bg-slate-950/70 border border-slate-800/80 rounded-lg p-2 space-y-1 text-[11px]">
                          <div className="flex justify-between">
                            <span className="text-slate-500">Trigger Zone:</span>
                            <span className="text-amber-300 font-bold">
                              {item.trigger_zone_low != null && item.trigger_zone_high != null
                                ? `${formatSymbolPrice(item.symbol, item.trigger_zone_low)} - ${formatSymbolPrice(item.symbol, item.trigger_zone_high)}`
                                : entryVal != null
                                ? formatSymbolPrice(item.symbol, entryVal)
                                : "-"}
                            </span>
                          </div>
                          <div className="flex justify-between">
                            <span className="text-slate-500">Planned Entry:</span>
                            <span className="text-white font-bold">
                              {entryVal != null ? formatSymbolPrice(item.symbol, entryVal) : "-"}
                            </span>
                          </div>
                          <div className="flex justify-between">
                            <span className="text-slate-500">SL / TP2:</span>
                            <span>
                              <span className="text-rose-400">
                                {slVal != null ? formatSymbolPrice(item.symbol, slVal) : "-"}
                              </span>
                              <span className="text-slate-600 mx-1">/</span>
                              <span className="text-emerald-400">
                                {tp2Val != null ? formatSymbolPrice(item.symbol, tp2Val) : "-"}
                              </span>
                            </span>
                          </div>
                        </div>

                        <div className="text-[11px] text-slate-400 flex justify-between items-center">
                          <span>Distance: {Math.abs(item.distance_points ?? 0)} pts</span>
                          {item.lots && <span className="text-slate-300">{item.lots} lots</span>}
                          <span className="text-emerald-400 font-bold">RR: {item.rr_ratio}R</span>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Developing Radar Cards Grid */}
            {filteredWatchlist.length === 0 ? (
              <div className="py-12 text-center text-slate-500 font-mono text-xs">
                No active setups currently developing. Next packet evaluation scheduled in {selectedInterval}s.
              </div>
            ) : splitView ? (
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
                {/* Scalp Column */}
                <div className="space-y-3">
                  <div className="text-xs font-bold font-mono text-cyan-400 uppercase tracking-wider flex items-center gap-1.5 pb-1 border-b border-cyan-900/40">
                    <Zap className="w-4 h-4" />
                    <span>⚡ SCALP RADAR ({scalpSetups.length})</span>
                  </div>
                  {scalpSetups.length === 0 ? (
                    <div className="py-8 text-center text-slate-600 font-mono text-xs">
                      No scalping setups on radar.
                    </div>
                  ) : (
                    scalpSetups.map((item: any, idx: number) => renderRadarCard(item, idx, "SCALP"))
                  )}
                </div>

                {/* Swing Column */}
                <div className="space-y-3">
                  <div className="text-xs font-bold font-mono text-indigo-400 uppercase tracking-wider flex items-center gap-1.5 pb-1 border-b border-indigo-900/40">
                    <Compass className="w-4 h-4" />
                    <span>🌊 SWING RADAR ({swingSetups.length})</span>
                  </div>
                  {swingSetups.length === 0 ? (
                    <div className="py-8 text-center text-slate-600 font-mono text-xs">
                      No swing setups on radar.
                    </div>
                  ) : (
                    swingSetups.map((item: any, idx: number) => renderRadarCard(item, idx, "SWING"))
                  )}
                </div>
              </div>
            ) : radarSubView === "ACTIONABLE" ? null : (
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                {filteredWatchlist
                  .filter((item: any) => {
                    if (radarSubView === "SCALP") return (item.trade_style || item.setup_mode) === "SCALP";
                    if (radarSubView === "SWING") return (item.trade_style || item.setup_mode) === "SWING";
                    return true;
                  })
                  .map((item: any, idx: number) =>
                    renderRadarCard(
                      item,
                      idx,
                      (item.trade_style || item.setup_mode) === "SWING" ? "SWING" : "SCALP"
                    )
                  )}
              </div>
            )}

            {/* Live Position HWM Ratchet & Reversal Monitor Feed */}
            {monitorEvents.length > 0 && (
              <div className="mt-4 p-3 rounded-xl bg-[#0a0f18] border border-slate-800/80 space-y-2">
                <div className="text-[11px] font-mono font-bold text-cyan-300 uppercase tracking-wider flex items-center gap-1.5">
                  <Activity className="w-3.5 h-3.5 text-cyan-400" />
                  <span>Live Position HWM Ratchet & Reversal Feed ({monitorEvents.length})</span>
                </div>
                <div className="space-y-1 max-h-36 overflow-y-auto font-mono text-[11px]">
                  {monitorEvents.slice(0, 8).map((ev: any, i: number) => (
                    <div key={i} className="flex items-center justify-between gap-2 px-2 py-1 rounded bg-slate-900/70 border border-slate-800/60">
                      <div className="flex items-center gap-2 truncate">
                        <span className="px-1.5 py-0.2 rounded text-[9px] font-bold bg-cyan-950 text-cyan-300 border border-cyan-800/50">
                          {ev.type}
                        </span>
                        <span className="font-bold text-white">{ev.symbol}</span>
                        <span className="text-slate-300 truncate">{ev.message}</span>
                      </div>
                      <span className="text-[10px] text-slate-500 shrink-0">{ev.timestamp_ist}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>

          {/* Scanner Cadence & Timeframe Configuration Bar */}
          <div className="bg-[#0f1623] border border-slate-800/80 rounded-2xl p-4 shadow-xl flex flex-wrap items-center justify-between gap-4">
            <div className="flex items-center gap-3">
              <Clock className="w-5 h-5 text-cyan-400" />
              <div>
                <div className="font-bold text-white text-xs font-mono">AUTONOMOUS SCANNER CADENCE</div>
                <div className="text-[10px] text-slate-400">Select multi-pair packet polling interval</div>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {[30, 60, 120, 300, 900, 1800].map((sec) => (
                <button
                  key={sec}
                  onClick={() => setSelectedInterval(sec)}
                  className={`px-3 py-1 rounded-lg text-xs font-mono font-bold transition ${
                    selectedInterval === sec
                      ? "bg-cyan-500 text-slate-950 shadow-md"
                      : "bg-slate-900 text-slate-400 hover:text-white border border-slate-800"
                  }`}
                >
                  {sec < 60 ? `${sec}s` : `${sec / 60}m`}
                </button>
              ))}

              <button
                onClick={handleSaveScannerConfig}
                disabled={isSavingConfig}
                className="ml-2 px-3.5 py-1.5 bg-cyan-600 hover:bg-cyan-500 text-slate-950 font-bold font-mono text-xs rounded-xl shadow-md transition disabled:opacity-50"
              >
                {isSavingConfig ? "Saving..." : "Save Cadence"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* =========================================================================
          MODAL: 5-GATE INSTITUTIONAL PROMPT INSPECTOR
          ========================================================================= */}
      {promptModalOpen && (
        <div className="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4">
          <div className="bg-[#0f1623] border border-slate-700 rounded-2xl max-w-4xl w-full max-h-[85vh] flex flex-col shadow-2xl overflow-hidden font-sans">
            {/* Modal Header */}
            <div className="p-4 border-b border-slate-800 flex items-center justify-between bg-[#0a0f19]">
              <div className="flex items-center gap-2.5">
                <Sparkles className="w-5 h-5 text-purple-400" />
                <h3 className="font-bold text-white text-sm font-mono">
                  INSTITUTIONAL 5-GATE GEMINI SUPERVISOR SYSTEM PROMPT
                </h3>
              </div>

              <div className="flex items-center gap-2">
                <button
                  onClick={handleCopyPrompt}
                  className="flex items-center gap-1.5 px-3 py-1 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded-lg text-xs font-mono font-semibold transition"
                >
                  {copiedPrompt ? (
                    <>
                      <Check className="w-3.5 h-3.5 text-emerald-400" />
                      <span className="text-emerald-400">Copied!</span>
                    </>
                  ) : (
                    <>
                      <Copy className="w-3.5 h-3.5 text-slate-400" />
                      <span>Copy Prompt</span>
                    </>
                  )}
                </button>

                <button
                  onClick={() => setPromptModalOpen(false)}
                  className="p-1 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800 transition"
                >
                  <X className="w-5 h-5" />
                </button>
              </div>
            </div>

            {/* Modal Content */}
            <div className="p-4 overflow-y-auto flex-1 font-mono text-xs bg-[#080c14] space-y-3">
              {Object.keys(promptDailyTokens).length > 0 && (
                <div className="p-3 rounded-xl bg-slate-900/80 border border-slate-800/80">
                  <div className="text-[10px] uppercase text-slate-400 font-bold mb-2">
                    Today&apos;s Token Usage by Model (UTC)
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {Object.entries(promptDailyTokens).map(([m, info]: [string, any]) => (
                      <div
                        key={m}
                        className="px-2.5 py-1 rounded-lg bg-slate-950 border border-slate-800 text-[11px] text-slate-200"
                      >
                        <span className="text-indigo-400 font-bold">{m}</span>:{" "}
                        {Number(info?.total_tokens || 0).toLocaleString()} tok ({info?.calls || 0} calls)
                      </div>
                    ))}
                  </div>
                </div>
              )}
              {promptLoading ? (
                <div className="py-20 text-center text-slate-500">Loading prompt schema...</div>
              ) : (
                <pre className="text-slate-300 whitespace-pre-wrap leading-relaxed select-text font-mono text-[11px] bg-slate-950 p-4 rounded-xl border border-slate-800/80">
                  {promptPreviewText}
                </pre>
              )}
            </div>

            {/* Modal Footer */}
            <div className="p-3 border-t border-slate-800 bg-[#0a0f19] flex justify-between items-center text-[11px] text-slate-500 font-mono">
              <span>Deterministic JSON audit enforced via Pydantic response schema.</span>
              <button
                onClick={() => setPromptModalOpen(false)}
                className="px-3 py-1 bg-slate-800 text-slate-300 rounded-lg hover:text-white"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );

  // Helper function to render a Scalp or Swing Radar Card
  function renderRadarCard(item: any, idx: number, cardType: "SCALP" | "SWING") {
    const isBull = item.watch_bias === "BULLISH_WATCH";
    const isScalp = cardType === "SCALP";

    return (
      <div
        key={`${item.symbol}-${idx}`}
        className={`bg-slate-950 rounded-xl p-3.5 space-y-2.5 transition border ${
          isScalp
            ? "border-cyan-900/40 hover:border-cyan-600/60"
            : "border-indigo-900/40 hover:border-indigo-600/60"
        }`}
      >
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <span className="font-bold text-white text-sm font-mono">{item.symbol}</span>
            <span
              className={`px-1.5 py-0.5 rounded text-[10px] font-bold flex items-center gap-1 ${
                isBull
                  ? "bg-emerald-500/10 text-emerald-400 border border-emerald-500/20"
                  : "bg-red-500/10 text-red-400 border border-red-500/20"
              }`}
            >
              {isBull ? <TrendingUp className="w-3 h-3" /> : <TrendingDown className="w-3 h-3" />}
              <span>{item.watch_bias}</span>
            </span>
            <span
              className={`text-[9px] px-1.5 py-0.2 rounded font-black ${
                isScalp
                  ? "bg-cyan-950 text-cyan-300 border border-cyan-800"
                  : "bg-indigo-950 text-indigo-300 border border-indigo-800"
              }`}
            >
              {isScalp ? "⚡ SCALP" : "🌊 SWING"}
            </span>
            {item.session_status_label && (
              <span
                title={item.session_reason || item.session_status_label}
                className={`text-[9px] px-1.5 py-0.5 rounded font-mono font-bold border ${
                  item.session_allowed !== false
                    ? "bg-emerald-950/60 text-emerald-300 border-emerald-700/50"
                    : "bg-amber-950/70 text-amber-300 border-amber-700/60"
                }`}
              >
                {item.session_status_label}
              </span>
            )}
          </div>

          {/* Proximity / Status Tag */}
          <span
            className={`px-2 py-0.5 rounded text-[10px] font-bold font-mono ${
              item.status === "TRIGGER_READY"
                ? "bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 animate-pulse"
                : item.status === "APPROACHING"
                ? "bg-amber-500/20 text-amber-400 border border-amber-500/30"
                : "bg-slate-800 text-slate-400"
            }`}
          >
            {item.status === "TRIGGER_READY"
              ? "🎯 TRIGGER READY"
              : item.status === "APPROACHING"
              ? `⚡ ${Math.abs(item.distance_points ?? 0)} pts away`
              : `⏳ ${Math.abs(item.distance_points ?? 0)} pts away`}
          </span>
        </div>

        {/* Dynamic Context Header (Scalp TTL + Spread Impact VS Swing HTF + Multi-Day R:R) */}
        <div className="flex items-center justify-between text-[10px] font-mono px-2 py-1 bg-slate-900/60 rounded">
          {isScalp ? (
            <>
              <span className="text-cyan-400">
                TF: {item.planning_tf || "M15"} → {item.execution_tf || "M5"}
              </span>
              <span className="text-amber-400">
                Spread drag: {item.spread_impact_pct ?? "4.2"}% of SL
              </span>
            </>
          ) : (
            <>
              <span className="text-indigo-400">
                TF: {item.planning_tf || "H4"} → {item.execution_tf || "H1"}
              </span>
              <span className="text-emerald-400 font-bold">
                Target: +{item.projected_rr ?? "3.0"}R Structure
              </span>
            </>
          )}
        </div>

        {/* Trigger Zone & Planned Coordinates */}
        <div className="bg-slate-900/80 p-2.5 rounded-lg border border-slate-800/80 font-mono text-[11px] space-y-1.5">
          <div className="flex justify-between text-slate-400">
            <span>Trigger Zone:</span>
            <span className="text-amber-400 font-bold">
              {item.trigger_zone_low} - {item.trigger_zone_high}
            </span>
          </div>
          <div className="flex justify-between text-slate-400">
            <span>Planned Entry:</span>
            <span className="text-white font-bold">{item.planned_entry}</span>
          </div>
          <div className="flex justify-between text-slate-400">
            <span>SL / TP1 (70% @ Nearest H1):</span>
            <span>
              <span className="text-red-400">{item.planned_sl}</span>
              <span className="text-slate-600 mx-1">/</span>
              <span className="text-cyan-300 font-bold">{item.planned_tp1 ?? "-"}</span>
            </span>
          </div>
          <div className="flex justify-between text-slate-400">
            <span>TP2 (30% @ H4, ADR-Capped):</span>
            <span className="text-emerald-400 font-bold">{item.planned_tp2 ?? "-"}</span>
          </div>
          <div className="flex justify-between text-slate-400">
            <span>Risk / Reward &amp; Hold:</span>
            <span className="text-cyan-400 font-bold">
              {item.rr_ratio}R · {item.recommended_hold_hours ? `${item.recommended_hold_hours}h` : isScalp ? "1-4h" : "6-24h"}
            </span>
          </div>
          {item.alternative_horizon_plan && item.alternative_horizon_plan.tp1 && (
            <div className="flex justify-between items-center text-[10px] pt-1 border-t border-slate-800/60">
              <span className="text-slate-400">Alt Horizon ({item.alternative_horizon_plan.style}):</span>
              <span
                className={`px-1.5 py-0.5 rounded font-bold ${
                  item.alternative_horizon_plan.viability === "HIGH"
                    ? "bg-emerald-950/60 text-emerald-300 border border-emerald-800/50"
                    : "bg-slate-800 text-slate-400"
                }`}
              >
                TP1 {item.alternative_horizon_plan.tp1} · {item.alternative_horizon_plan.net_rr ?? "-"}R ({item.alternative_horizon_plan.viability})
              </span>
            </div>
          )}
        </div>

        {/* Visual Proximity Progress Bar */}
        <div>
          <div className="flex justify-between text-[10px] text-slate-400 mb-1">
            <span>Proximity to Trigger</span>
            <span className="font-bold text-white">{item.proximity_pct ?? 70}%</span>
          </div>
          <div className="w-full bg-slate-900 rounded-full h-1.5 overflow-hidden">
            <div
              style={{ width: `${item.proximity_pct ?? 70}%` }}
              className={`h-full rounded-full transition-all ${
                (item.proximity_pct ?? 70) >= 85
                  ? "bg-emerald-500"
                  : (item.proximity_pct ?? 70) >= 60
                  ? "bg-cyan-500"
                  : "bg-amber-500"
              }`}
            />
          </div>
        </div>

        {/* Condition & Expiration Window */}
        <div className="text-[11px] text-slate-300 space-y-0.5">
          <div className="text-slate-400 font-semibold text-[10px]">Trigger Condition:</div>
          <div className="text-[11px] text-slate-300 line-clamp-2">
            {item.trigger_condition || "Waiting for key support/resistance sweep"}
          </div>
          {item.primary_invalidation_risk && (
            <div className="text-[10px] text-rose-300/90 mt-1 line-clamp-1 font-mono">
              ⚠ Invalidation Risk: {item.primary_invalidation_risk}
            </div>
          )}
          <div className="text-[10px] text-slate-500 mt-1 flex justify-between font-mono">
            <span>Window: {item.expected_window || "Next 1-2 hours"}</span>
            {item.invalidation_price > 0 && (
              <span>Cancel: {item.invalidation_price}</span>
            )}
          </div>
        </div>

        {/* Action Button */}
        <div className="flex gap-2 pt-1 border-t border-slate-800/60">
          <button
            onClick={() => handleSendTelegramAlert(item)}
            className="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 text-slate-300 rounded-lg text-xs font-semibold border border-slate-800 transition flex items-center gap-1.5"
            title="Broadcast setup alert to configured Telegram channel"
          >
            <Send className="w-3.5 h-3.5 text-blue-400" />
            <span>Alert</span>
          </button>
          <div className="flex-1 py-1.5 bg-emerald-950/40 border border-emerald-800/40 text-emerald-300 rounded-lg text-xs font-bold flex items-center justify-center gap-1.5 font-mono">
            <Target className="w-3.5 h-3.5 text-emerald-400" />
            <span>AUTO Execution Monitored</span>
          </div>
        </div>
      </div>
    );
  }
};
