import React, { useEffect, useState } from "react";
import {
  ShieldAlert,
  Layers,
  CheckCircle2,
  AlertOctagon,
  Pause,
  AlertTriangle,
  Eye,
  UserCheck,
  Menu,
  X,
} from "lucide-react";
import { fmtUsd, fmtPct } from "../utils/format";
import { api } from "../services/api";

interface TopCommandBarProps {
  accountType: string;
  executionMode: string;
  isMt5Connected?: boolean;
  dbHealthy?: boolean;
  isWsConnected?: boolean;
  balance?: number;
  equity: number;
  floatingPnl: number;
  marginUsagePct?: number;
  dailyDdPct: number;
  weeklyDdPct?: number;
  riskState?: string;
  openExposureCount?: number;
  onSwitchAccount: (type: string, confirmToken?: string) => Promise<any>;
  onSwitchMode: (mode: string) => Promise<any>;
  onPanicFlatten: () => Promise<any>;
  circuitBreakerStatus?: {
    status: string;
    tripped: boolean;
    reason?: string | null;
    until_ist?: string | null;
    code?: string | null;
    last_event?: { title?: string; reason?: string | null; at_ist?: string | null; component?: string } | null;
  };
  openRiskPct?: number;
  maxRiskPct?: number;
  liveSmallRiskPct?: number;
  paperTradingEnabled?: boolean;
}

export const TopCommandBar: React.FC<TopCommandBarProps> = ({
  accountType,
  executionMode,
  equity,
  floatingPnl,
  dailyDdPct,
  openExposureCount = 0,
  onSwitchAccount,
  onSwitchMode,
  onPanicFlatten,
  circuitBreakerStatus = { status: "HEALTHY", tripped: false },
  openRiskPct = 0.0,
  maxRiskPct = 2.0,
  liveSmallRiskPct = 0.1,
  paperTradingEnabled = false,
}) => {
  const [showPanicConfirm, setShowPanicConfirm] = useState(false);
  const [showMobileDrawer, setShowMobileDrawer] = useState(false);
  const [showSwitchConfirm, setShowSwitchConfirm] = useState(false);
  const [targetAccount, setTargetAccount] = useState<string>("");
  const [liveChallengeCode, setLiveChallengeCode] = useState<string>("");
  const [liveChallengeTimer, setLiveChallengeTimer] = useState<number>(0);
  const [liveTypedInput, setLiveTypedInput] = useState<string>("");
  const [liveChallengeError, setLiveChallengeError] = useState<string>("");
  const [isProcessing, setIsProcessing] = useState(false);

  useEffect(() => {
    if (!showSwitchConfirm || targetAccount !== "LIVE" || liveChallengeTimer <= 0) return;
    const t = window.setInterval(() => {
      setLiveChallengeTimer((prev) => Math.max(0, prev - 1));
    }, 1000);
    return () => clearInterval(t);
  }, [showSwitchConfirm, targetAccount, liveChallengeTimer]);

  const requestNewLiveChallenge = async () => {
    setLiveChallengeError("");
    setLiveTypedInput("");
    try {
      const ch = await api.accounts.requestLiveChallenge();
      setLiveChallengeCode(ch.challenge_code);
      setLiveChallengeTimer(ch.expires_in_sec || 60);
    } catch (e: any) {
      setLiveChallengeError(e?.message || "Failed to request LIVE challenge code.");
    }
  };

  const handleAccountSwitchClick = async (type: string) => {
    if (type === accountType) return;
    setTargetAccount(type);
    setLiveChallengeCode("");
    setLiveChallengeTimer(0);
    setLiveTypedInput("");
    setLiveChallengeError("");
    setShowSwitchConfirm(true);
    if (type === "LIVE") {
      await requestNewLiveChallenge();
    }
  };

  const confirmAccountSwitch = async () => {
    setIsProcessing(true);
    try {
      const confirmToken = targetAccount === "LIVE" ? liveTypedInput.trim() : undefined;
      await onSwitchAccount(targetAccount, confirmToken);
      setShowSwitchConfirm(false);
    } catch (e: any) {
      if (targetAccount === "LIVE") {
        setLiveChallengeError(e?.message || "LIVE switch failed.");
      }
    } finally {
      setIsProcessing(false);
    }
  };

  const handlePanicClick = async () => {
    setIsProcessing(true);
    try {
      await onPanicFlatten();
    } finally {
      setIsProcessing(false);
      setShowPanicConfirm(false);
    }
  };

  const isAuto = executionMode === "AUTO";
  const isCircuitBreakerTripped =
    circuitBreakerStatus?.tripped || circuitBreakerStatus?.status === "PAUSED";

  const displayAccountBadge = paperTradingEnabled ? "PAPER" : accountType;

  return (
    <header className="sticky top-0 z-40 border-b border-slate-800/80 bg-[#080c14]/95 backdrop-blur-md px-2.5 md:px-4 h-14 min-h-[56px] flex items-center justify-between gap-2 md:gap-4 text-xs shadow-lg select-none safe-top">
      {/* =========================================================================
          MOBILE COMPACT BAR (< md): Account Badge, Mode, Equity/PnL, 1-tap Flatten, Menu Drawer
          ========================================================================= */}
      <div className="flex md:hidden items-center justify-between w-full gap-1.5 min-w-0">
        <div className="flex items-center gap-1.5 min-w-0">
          <span
            className={`px-1.5 py-1 rounded text-[10px] font-mono font-black shrink-0 ${
              paperTradingEnabled
                ? "bg-purple-600/30 text-purple-300 border border-purple-500/50"
                : accountType === "LIVE"
                ? "bg-rose-600 text-white"
                : "bg-cyan-600 text-slate-950"
            }`}
          >
            {displayAccountBadge}
          </span>
          <span
            className={`px-1.5 py-1 rounded text-[10px] font-mono font-bold shrink-0 border ${
              executionMode === "AUTO"
                ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/40"
                : executionMode === "COPILOT"
                ? "bg-cyan-500/15 text-cyan-300 border-cyan-500/40"
                : executionMode === "MONITOR"
                ? "bg-amber-500/15 text-amber-300 border-amber-500/40"
                : "bg-rose-500/15 text-rose-300 border-rose-500/40"
            }`}
          >
            {executionMode}
          </span>
          <div className="min-w-0 font-mono leading-tight pl-0.5">
            <div className="text-[11px] font-bold text-slate-100 tabular-nums truncate">{fmtUsd(equity)}</div>
            <div
              className={`text-[10px] font-bold tabular-nums truncate ${
                floatingPnl > 0 ? "text-emerald-400" : floatingPnl < 0 ? "text-rose-400" : "text-slate-400"
              }`}
            >
              {fmtUsd(floatingPnl, true)}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          <button
            onClick={() => setShowPanicConfirm(true)}
            className="min-h-[44px] px-2.5 bg-rose-600 active:bg-rose-700 text-white font-bold rounded-lg text-[11px] font-mono flex items-center gap-1 shadow"
            aria-label="Panic Flatten All Positions"
          >
            <ShieldAlert className="w-4 h-4 shrink-0" />
            <span>FLAT</span>
          </button>
          <button
            onClick={() => setShowMobileDrawer(true)}
            className="min-h-[44px] min-w-[44px] flex items-center justify-center rounded-lg bg-[#0f1623] border border-slate-800 text-slate-200"
            aria-label="Open Controls Menu"
          >
            <Menu className="w-5 h-5" />
          </button>
        </div>
      </div>

      {/* =========================================================================
          DESKTOP LEFT CLUSTER: Brand & Master Engine Switch
          ========================================================================= */}
      <div className="hidden md:flex items-center gap-3.5 shrink-0 whitespace-nowrap">
        <div className="flex items-center gap-2.5" title="TP Portal - Tushar Phalak">
          <div className="w-8 h-8 rounded-lg bg-cyan-600/15 border border-cyan-500/30 flex items-center justify-center font-black text-cyan-400 tracking-wider text-xs shadow-[0_0_12px_rgba(6,182,212,0.15)]">
            TP
          </div>
          <div className="hidden sm:block">
            <div className="font-bold text-slate-100 tracking-wide flex items-center gap-1.5 text-xs font-mono leading-none">
              <span>TP Portal</span>
            </div>
            <div className="text-[10px] text-slate-400 font-mono mt-0.5">Tushar Phalak</div>
          </div>
        </div>

        <div className="h-6 w-px bg-slate-800/80 hidden sm:block" />

        {/* Master Engine Mode Selector: AUTO | COPILOT | MONITOR | HALTED */}
        <div className="flex items-center bg-[#0b101b] p-0.5 rounded-lg border border-slate-800/90 shadow-inner">
          <button
            onClick={() => onSwitchMode("AUTO")}
            className={`flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-mono font-bold transition-all ${
              executionMode === "AUTO"
                ? "bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 shadow-[0_0_10px_rgba(16,185,129,0.2)]"
                : "text-slate-400 hover:text-slate-200"
            }`}
            title="Autonomous execution enabled (Market + Limit orders)"
          >
            <span
              className={`w-1.5 h-1.5 rounded-full ${
                executionMode === "AUTO" ? "bg-emerald-400 animate-pulse" : "bg-slate-600"
              }`}
            />
            <span>AUTO</span>
          </button>

          <button
            onClick={() => onSwitchMode("COPILOT")}
            className={`flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-mono font-bold transition-all ${
              executionMode === "COPILOT"
                ? "bg-cyan-500/20 text-cyan-300 border border-cyan-500/40"
                : "text-slate-400 hover:text-slate-200"
            }`}
            title="Copilot mode: stages PLANNED trades and waits for manual approval"
          >
            <UserCheck className="w-3 h-3" />
            <span>COPILOT</span>
          </button>

          <button
            onClick={() => onSwitchMode("MONITOR")}
            className={`flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-mono font-bold transition-all ${
              executionMode === "MONITOR"
                ? "bg-amber-500/20 text-amber-300 border border-amber-500/40"
                : "text-slate-400 hover:text-slate-200"
            }`}
            title="Monitor mode: records AI analysis reports only, zero orders"
          >
            <Eye className="w-3 h-3" />
            <span>MONITOR</span>
          </button>

          <button
            onClick={() => onSwitchMode("HALTED")}
            className={`flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-mono font-bold transition-all ${
              executionMode === "HALTED"
                ? "bg-rose-500/20 text-rose-300 border border-rose-500/40 shadow-[0_0_10px_rgba(244,63,94,0.2)]"
                : "text-slate-400 hover:text-slate-200"
            }`}
            title="Engine halted: zero scanning, zero broker orders"
          >
            <Pause className="w-3 h-3 text-rose-400" />
            <span>HALTED</span>
          </button>
        </div>
      </div>

      {/* =========================================================================
          CENTER CLUSTER: Clean Portfolio Guardrails Strip
          ========================================================================= */}
      <div className="hidden lg:flex items-center gap-2.5 shrink-0">
        {/* Positions Pill */}
        <div
          className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border font-mono text-[11px] ${
            openExposureCount >= 5
              ? "bg-rose-950/40 border-rose-500/40 text-rose-300"
              : openExposureCount >= 4
              ? "bg-amber-950/40 border-amber-500/40 text-amber-300"
              : "bg-[#0f1623] border-slate-800 text-slate-300"
          }`}
          title={`Global Open Positions: ${openExposureCount} out of 5 maximum portfolio cap`}
        >
          <Layers className="w-3.5 h-3.5 text-cyan-400 shrink-0" />
          <span className="text-slate-400 text-[10px]">POS</span>
          <span className="font-bold tabular-nums">{openExposureCount}/5</span>
        </div>

        {/* Portfolio Risk Pill (RiskGovernor Live SL Open Risk % vs Max Cap) */}
        <div
          className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border font-mono text-[11px] ${
            openRiskPct >= maxRiskPct * 0.9
              ? "bg-rose-950/40 border-rose-500/40 text-rose-300"
              : openRiskPct >= maxRiskPct * 0.65
              ? "bg-amber-950/40 border-amber-500/40 text-amber-300"
              : "bg-[#0f1623] border-slate-800 text-slate-300"
          }`}
          title={`RiskGovernor Open SL Risk: ${fmtPct(openRiskPct)} / ${fmtPct(maxRiskPct)} total cap (LIVE_SMALL per-trade cap: ${fmtPct(liveSmallRiskPct)})`}
        >
          <AlertTriangle
            className={`w-3.5 h-3.5 shrink-0 ${
              openRiskPct >= maxRiskPct * 0.9
                ? "text-rose-400"
                : openRiskPct >= maxRiskPct * 0.65
                ? "text-amber-400"
                : "text-emerald-400"
            }`}
          />
          <span className="text-slate-400 text-[10px]">RISK</span>
          <span
            className={`font-bold tabular-nums ${
              openRiskPct >= maxRiskPct * 0.9
                ? "text-rose-300"
                : openRiskPct >= maxRiskPct * 0.65
                ? "text-amber-300"
                : "text-emerald-300"
            }`}
          >
            {fmtPct(openRiskPct)} / {fmtPct(maxRiskPct)}
          </span>
        </div>

        {/* Circuit Breaker Pill */}
        <div
          className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border font-mono text-[11px] ${
            isCircuitBreakerTripped
              ? "bg-rose-950/60 border-rose-500/60 text-rose-300 animate-pulse"
              : "bg-[#0f1623] border-slate-800 text-slate-300"
          }`}
          title={
            isCircuitBreakerTripped
              ? `Circuit Breaker PAUSED${circuitBreakerStatus?.until_ist ? ` until ${circuitBreakerStatus.until_ist}` : ""}: ${circuitBreakerStatus?.reason || "Daily Drawdown Limit"} (DD: ${fmtPct(dailyDdPct)})`
              : `Daily Drawdown Circuit Breaker: HEALTHY (Realized DD: ${fmtPct(dailyDdPct)})` +
                (circuitBreakerStatus?.last_event
                  ? `\nLast event: ${circuitBreakerStatus.last_event.title || ""}${circuitBreakerStatus.last_event.at_ist ? ` at ${circuitBreakerStatus.last_event.at_ist}` : ""}${circuitBreakerStatus.last_event.reason ? ` - ${circuitBreakerStatus.last_event.reason}` : ""}`
                  : "")
          }
        >
          {isCircuitBreakerTripped ? (
            <AlertOctagon className="w-3.5 h-3.5 text-rose-400 shrink-0" />
          ) : (
            <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
          )}
          <span className="text-slate-400 text-[10px]">CB</span>
          <span
            className={`font-bold ${
              isCircuitBreakerTripped ? "text-rose-400" : "text-emerald-400"
            }`}
          >
            {isCircuitBreakerTripped ? "PAUSED" : "HEALTHY"}
          </span>
          {isCircuitBreakerTripped && circuitBreakerStatus?.reason ? (
            <span className="hidden xl:inline max-w-[260px] truncate text-rose-300/90 text-[10px]">
              {circuitBreakerStatus.reason}
            </span>
          ) : null}
        </div>
      </div>

      {/* =========================================================================
          DESKTOP RIGHT CLUSTER: Account Type, Equity & Emergency Kill-Switch
          ========================================================================= */}
      <div className="hidden md:flex items-center gap-2.5 shrink-0 whitespace-nowrap">
        {paperTradingEnabled && (
          <span
            className="px-2 py-1 rounded-md bg-purple-600/25 border border-purple-500/50 text-purple-300 font-mono font-black text-[10px] tracking-wider"
            title="Paper Trading Mode active: offline executions are recorded as PAPER and excluded from live PnL/risk caps"
          >
            PAPER
          </span>
        )}
        {/* Account Switcher: DEMO vs LIVE */}
        <div className="inline-flex items-center bg-[#0b101b] p-0.5 rounded-lg border border-slate-800 shrink-0">
          <button
            onClick={() => handleAccountSwitchClick("DEMO")}
            className={`px-2.5 py-1 rounded text-[10px] font-bold font-mono transition ${
              accountType === "DEMO"
                ? "bg-cyan-600 text-slate-950 shadow-sm"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            DEMO
          </button>
          <button
            onClick={() => handleAccountSwitchClick("LIVE")}
            className={`px-2.5 py-1 rounded text-[10px] font-bold font-mono transition ${
              accountType === "LIVE"
                ? "bg-rose-600 text-white shadow-sm animate-pulse"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            LIVE
          </button>
        </div>

        {/* Live Equity & Floating PnL */}
        <div className="bg-[#0f1623] px-3 py-1.5 rounded-lg border border-slate-800 inline-flex items-center gap-2.5 font-mono text-xs shrink-0">
          <div>
            <span className="text-[10px] text-slate-400 uppercase mr-1.5">EQ</span>
            <span className="font-bold text-slate-100 tabular-nums">{fmtUsd(equity)}</span>
          </div>
          <div className="h-3.5 w-px bg-slate-800" />
          <div
            className={`font-bold tabular-nums ${
              floatingPnl > 0
                ? "text-emerald-400"
                : floatingPnl < 0
                ? "text-rose-400"
                : "text-slate-400"
            }`}
            title="Live floating unrealized P&L across all active MT5 positions"
          >
            {fmtUsd(floatingPnl, true)}
          </div>
        </div>

        {/* Emergency Panic Flatten Button */}
        <div className="relative inline-block shrink-0">
          <button
            onClick={() => setShowPanicConfirm((prev) => !prev)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-rose-600 hover:bg-rose-500 active:bg-rose-700 text-white font-bold rounded-lg text-[11px] font-mono shadow-md shadow-rose-950/50 transition"
            title="Emergency Panic Flatten: Close all open positions & cancel pending orders"
          >
            <ShieldAlert className="w-3.5 h-3.5 shrink-0" />
            <span>FLATTEN</span>
          </button>

          {showPanicConfirm && (
            <div className="absolute right-0 top-full mt-2 z-50 bg-[#0f1623] border border-rose-500/80 rounded-xl p-3.5 shadow-2xl w-64 space-y-2.5 text-left select-text whitespace-normal">
              <div className="flex items-center gap-2 text-rose-400 font-bold text-xs font-mono">
                <AlertOctagon className="w-4 h-4 shrink-0 text-rose-400" />
                <span>FLATTEN ALL POSITIONS?</span>
              </div>
              <p className="text-[11px] text-slate-300 font-sans leading-tight">
                Immediately closes all open MT5 positions and cancels all pending orders across 14
                pairs.
              </p>
              <div className="flex items-center justify-end gap-2 pt-1 border-t border-slate-800">
                <button
                  onClick={() => setShowPanicConfirm(false)}
                  className="px-2.5 py-1 text-[11px] text-slate-400 hover:text-white font-mono rounded"
                >
                  Cancel
                </button>
                <button
                  onClick={handlePanicClick}
                  disabled={isProcessing}
                  className="px-3 py-1 text-[11px] bg-rose-600 hover:bg-rose-500 text-white font-bold font-mono rounded shadow disabled:opacity-50"
                >
                  {isProcessing ? "Closing..." : "Yes, Flatten All"}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Mobile Controls Drawer (< md) */}
      {showMobileDrawer && (
        <div
          className="md:hidden fixed inset-0 z-50 bg-black/80 backdrop-blur-xs flex items-end select-text whitespace-normal"
          onClick={() => setShowMobileDrawer(false)}
        >
          <div
            className="w-full bg-[#0f1623] border-t border-slate-700 rounded-t-2xl p-4 pb-6 safe-bottom space-y-4 max-h-[85dvh] overflow-y-auto"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-800 pb-2.5">
              <span className="font-mono font-bold text-white text-xs uppercase tracking-wider">
                Command &amp; Guardrail Controls
              </span>
              <button
                onClick={() => setShowMobileDrawer(false)}
                className="min-h-[44px] min-w-[44px] flex items-center justify-center text-slate-400 hover:text-white"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            <div className="space-y-1.5">
              <div className="text-[10px] font-mono text-slate-400 uppercase">Execution Mode</div>
              <div className="grid grid-cols-2 gap-2">
                {(["AUTO", "COPILOT", "MONITOR", "HALTED"] as const).map((m) => (
                  <button
                    key={m}
                    onClick={async () => {
                      await onSwitchMode(m);
                      setShowMobileDrawer(false);
                    }}
                    className={`min-h-[44px] rounded-xl font-mono font-bold text-xs border transition ${
                      executionMode === m
                        ? "bg-cyan-600/20 text-cyan-300 border-cyan-500/50"
                        : "bg-slate-900 text-slate-300 border-slate-800"
                    }`}
                  >
                    {m}
                  </button>
                ))}
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="text-[10px] font-mono text-slate-400 uppercase">Account Profile</div>
              <div className="grid grid-cols-2 gap-2">
                <button
                  onClick={() => {
                    setShowMobileDrawer(false);
                    handleAccountSwitchClick("DEMO");
                  }}
                  className={`min-h-[44px] rounded-xl font-mono font-bold text-xs ${
                    accountType === "DEMO" ? "bg-cyan-600 text-slate-950" : "bg-slate-900 text-slate-300 border border-slate-800"
                  }`}
                >
                  DEMO
                </button>
                <button
                  onClick={() => {
                    setShowMobileDrawer(false);
                    handleAccountSwitchClick("LIVE");
                  }}
                  className={`min-h-[44px] rounded-xl font-mono font-bold text-xs ${
                    accountType === "LIVE" ? "bg-rose-600 text-white" : "bg-slate-900 text-slate-300 border border-slate-800"
                  }`}
                >
                  LIVE
                </button>
              </div>
            </div>

            <div className="grid grid-cols-3 gap-2 font-mono text-[11px]">
              <div className="bg-slate-950 border border-slate-800 rounded-xl p-2.5 text-center">
                <div className="text-[9px] text-slate-500">POS</div>
                <div className="font-bold text-slate-100">{openExposureCount}/5</div>
              </div>
              <div className="bg-slate-950 border border-slate-800 rounded-xl p-2.5 text-center">
                <div className="text-[9px] text-slate-500">RISK</div>
                <div className="font-bold text-emerald-300">{fmtPct(openRiskPct)}</div>
              </div>
              <div className="bg-slate-950 border border-slate-800 rounded-xl p-2.5 text-center">
                <div className="text-[9px] text-slate-500">CB</div>
                <div className={`font-bold ${isCircuitBreakerTripped ? "text-rose-400" : "text-emerald-400"}`}>
                  {isCircuitBreakerTripped ? "PAUSED" : "OK"}
                </div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Mobile Panic Flatten Bottom Sheet Confirmation (< md) */}
      {showPanicConfirm && (
        <div
          className="md:hidden fixed inset-0 z-50 bg-black/80 backdrop-blur-xs flex items-end select-text whitespace-normal"
          onClick={() => setShowPanicConfirm(false)}
        >
          <div
            className="w-full bg-[#0f1623] border-t border-rose-500/70 rounded-t-2xl p-5 pb-7 safe-bottom space-y-4"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center gap-2 text-rose-400 font-bold text-sm font-mono">
              <AlertOctagon className="w-5 h-5 shrink-0" />
              <span>CONFIRM PANIC FLATTEN ALL</span>
            </div>
            <p className="text-xs text-slate-300 leading-relaxed">
              Immediately closes all open MT5 positions and cancels every resting limit order across all pairs.
            </p>
            <div className="grid grid-cols-2 gap-2.5">
              <button
                onClick={() => setShowPanicConfirm(false)}
                className="min-h-[44px] bg-slate-800 text-slate-200 font-mono font-bold rounded-xl text-xs"
              >
                Cancel
              </button>
              <button
                onClick={handlePanicClick}
                disabled={isProcessing}
                className="min-h-[44px] bg-rose-600 text-white font-mono font-bold rounded-xl text-xs disabled:opacity-50"
              >
                {isProcessing ? "Closing..." : "Flatten Now"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Confirmation Modal: Account Switch (Server-issued single-use LIVE challenge) */}
      {showSwitchConfirm && (
        <div className="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4 select-text whitespace-normal">
          <div className="bg-[#0f1623] border border-slate-700 rounded-xl p-5 max-w-sm w-full shadow-2xl space-y-4">
            <h3 className="text-sm font-bold text-white font-mono flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 text-amber-400" />
              <span>Switch Account Profile</span>
            </h3>
            <p className="text-xs text-slate-300">
              Are you sure you want to switch active account to{" "}
              <strong className={targetAccount === "LIVE" ? "text-rose-400" : "text-cyan-400"}>
                {targetAccount}
              </strong>
              ?
            </p>
            {targetAccount === "LIVE" && (
              <div className="space-y-2.5 p-3 rounded-lg bg-rose-950/30 border border-rose-500/40">
                <div className="flex items-center justify-between text-[11px] font-mono">
                  <span className="text-rose-300 font-bold">SINGLE-USE LIVE CHALLENGE</span>
                  <span className={liveChallengeTimer <= 10 ? "text-rose-400 font-bold" : "text-amber-300"}>
                    {liveChallengeTimer > 0 ? `${liveChallengeTimer}s` : "EXPIRED"}
                  </span>
                </div>
                {liveChallengeCode ? (
                  <div className="text-xs text-slate-200 font-mono">
                    Type exactly:{" "}
                    <code className="px-1.5 py-0.5 rounded bg-slate-900 text-rose-300 font-bold">
                      LIVE {liveChallengeCode}
                    </code>
                  </div>
                ) : (
                  <div className="text-xs text-slate-400">Requesting server challenge...</div>
                )}
                <input
                  type="text"
                  value={liveTypedInput}
                  onChange={(e) => setLiveTypedInput(e.target.value)}
                  placeholder={liveChallengeCode ? `LIVE ${liveChallengeCode}` : "LIVE XXXXXX"}
                  className="w-full px-3 py-2 rounded bg-[#080c14] border border-slate-700 text-slate-100 font-mono text-xs focus:outline-none focus:border-rose-500"
                />
                {liveChallengeTimer === 0 && (
                  <button
                    type="button"
                    onClick={requestNewLiveChallenge}
                    className="text-[11px] text-cyan-400 hover:text-cyan-300 underline font-mono"
                  >
                    Generate new 60s challenge code
                  </button>
                )}
                {liveChallengeError && (
                  <div className="text-[11px] text-rose-400 font-mono">{liveChallengeError}</div>
                )}
              </div>
            )}
            <div className="flex justify-end gap-2 pt-2 border-t border-slate-800">
              <button
                onClick={() => setShowSwitchConfirm(false)}
                className="px-3 py-1.5 text-xs text-slate-400 hover:text-white"
              >
                Cancel
              </button>
              <button
                onClick={confirmAccountSwitch}
                disabled={
                  isProcessing ||
                  (targetAccount === "LIVE" &&
                    (!liveChallengeCode ||
                      liveChallengeTimer <= 0 ||
                      liveTypedInput.trim() !== `LIVE ${liveChallengeCode}`))
                }
                className={`px-3 py-1.5 font-bold text-xs rounded font-mono disabled:opacity-40 ${
                  targetAccount === "LIVE"
                    ? "bg-rose-600 hover:bg-rose-500 text-white"
                    : "bg-cyan-600 hover:bg-cyan-500 text-slate-950"
                }`}
              >
                {isProcessing ? "Switching..." : "Confirm Switch"}
              </button>
            </div>
          </div>
        </div>
      )}
    </header>
  );
};
