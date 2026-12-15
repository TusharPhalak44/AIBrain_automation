import React, { useState, useEffect, useCallback } from "react";
import { useLiveStore } from "./hooks/useLiveStore";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { TopCommandBar } from "./components/TopCommandBar";
import { LeftNavRail, NavWorkspace } from "./components/common/LeftNavRail";
import { CockpitTab } from "./components/tabs/CockpitTab";
import { AIBrainTab } from "./components/tabs/AIBrainTab";
import { TradeBookTab } from "./components/tabs/TradeBookTab";
import { StrategyLabTab } from "./components/tabs/StrategyLabTab";
import { RulesLearningTab } from "./components/tabs/RulesLearningTab";
import { RiskPairSettingsTab } from "./components/tabs/RiskPairSettingsTab";
import { SettingsModal } from "./components/tabs/SettingsModal";
import { QuickSymbolSwitcher } from "./components/common/QuickSymbolSwitcher";
import { ToastProvider, useToast } from "./components/Toast";
import { getInstrument, getSymbolSession } from "./constants/instruments";
import { api, setAuthToken, getAuthToken, clearAuthToken } from "./services/api";
import { Lock } from "lucide-react";

const AuthGateScreen: React.FC<{ onAuthenticated: (token: string, persistSession: boolean) => void }> = ({
  onAuthenticated,
}) => {
  const [tokenInput, setTokenInput] = useState("");
  const [rememberSession, setRememberSession] = useState(false);
  const [error, setError] = useState("");
  const [verifying, setVerifying] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = tokenInput.trim();
    if (!cleaned) {
      setError("Enter your API_AUTH_TOKEN from .env.");
      return;
    }
    setVerifying(true);
    setError("");
    setAuthToken(cleaned, rememberSession);
    try {
      await api.settings.get();
      onAuthenticated(cleaned, rememberSession);
    } catch (err: any) {
      clearAuthToken();
      setError(err?.message || "Invalid API authentication token.");
    } finally {
      setVerifying(false);
    }
  };

  return (
    <div className="min-h-screen w-screen bg-[#080c14] text-slate-100 flex items-center justify-center p-4">
      <form
        onSubmit={handleSubmit}
        className="w-full max-w-md bg-[#0f1623] border border-slate-800 rounded-2xl p-6 shadow-2xl space-y-4"
      >
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-xl bg-cyan-600/15 border border-cyan-500/30 flex items-center justify-center text-cyan-400">
            <Lock className="w-5 h-5" />
          </div>
          <div>
            <h1 className="text-base font-bold font-mono text-white">TP Portal Authentication</h1>
            <p className="text-xs text-slate-400">
              Token stays in memory by default (optional tab-only sessionStorage; never localStorage).
            </p>
          </div>
        </div>
        <div className="space-y-1.5">
          <label className="block text-xs font-mono text-slate-300">API Bearer Token</label>
          <input
            type="password"
            value={tokenInput}
            onChange={(e) => setTokenInput(e.target.value)}
            placeholder="Paste API_AUTH_TOKEN from .env"
            autoFocus
            className="w-full px-3 py-2.5 rounded-lg bg-[#080c14] border border-slate-700 text-slate-100 text-sm font-mono focus:outline-none focus:border-cyan-500"
          />
        </div>
        <label className="flex items-center gap-2 text-xs text-slate-300 cursor-pointer select-none">
          <input
            type="checkbox"
            checked={rememberSession}
            onChange={(e) => setRememberSession(e.target.checked)}
            className="rounded border-slate-600 bg-slate-900 text-cyan-500 focus:ring-cyan-500"
          />
          <span>Keep me signed in on this device (sessionStorage only — clears when tab closes)</span>
        </label>
        {error && (
          <div className="text-xs text-rose-400 font-mono bg-rose-950/30 border border-rose-500/30 rounded-lg px-3 py-2">
            {error}
          </div>
        )}
        <button
          type="submit"
          disabled={verifying}
          className="w-full py-2.5 rounded-lg bg-cyan-600 hover:bg-cyan-500 text-slate-950 font-bold text-sm font-mono transition disabled:opacity-50"
        >
          {verifying ? "Verifying..." : "Unlock Trading Terminal"}
        </button>
      </form>
    </div>
  );
};

const AppContent: React.FC = () => {
  const [isAuthenticated, setIsAuthenticated] = useState(false);

  // Auto-verify opt-in sessionStorage token if present for this tab
  useEffect(() => {
    const existing = getAuthToken();
    if (!existing) return;
    api.settings
      .get()
      .then(() => setIsAuthenticated(true))
      .catch(() => {
        clearAuthToken();
        setIsAuthenticated(false);
      });
  }, []);
  const store = useLiveStore(isAuthenticated);
  const [currentWorkspace, setCurrentWorkspace] = useState<NavWorkspace>("COCKPIT");
  const [isRailCollapsed, setIsRailCollapsed] = useState<boolean>(() => {
    return localStorage.getItem("xm_nav_rail_collapsed") === "true";
  });
  const [isSettingsOpen, setIsSettingsOpen] = useState(false);
  const [paperTradingEnabled, setPaperTradingEnabled] = useState(false);
  const [isQuickSwitcherOpen, setIsQuickSwitcherOpen] = useState(false);
  const [guardrails, setGuardrails] = useState<any>(null);
  const [liveRulesCount, setLiveRulesCount] = useState<number>(0);
  const toast = useToast();

  const handleToggleRail = () => {
    setIsRailCollapsed((prev) => {
      const next = !prev;
      localStorage.setItem("xm_nav_rail_collapsed", String(next));
      return next;
    });
  };

  const fetchGuardrails = useCallback(async () => {
    try {
      const [grRes, rulesRes, stRes] = await Promise.all([
        api.ai.getRiskGuardrails(),
        api.ai.getRulesVault().catch(() => null),
        api.settings.get().catch(() => null),
      ]);
      if (grRes) setGuardrails(grRes);
      if (rulesRes && typeof rulesRes.live_count === "number") {
        setLiveRulesCount(rulesRes.live_count);
      }
      if (stRes && typeof stRes.paper_trading_enabled === "boolean") {
        setPaperTradingEnabled(stRes.paper_trading_enabled);
      }
    } catch {
      // ignore background error
    }
  }, []);

  useEffect(() => {
    const onAuthRequired = () => {
      clearAuthToken();
      setIsAuthenticated(false);
    };
    window.addEventListener("aibrain-auth-required", onAuthRequired);
    return () => window.removeEventListener("aibrain-auth-required", onAuthRequired);
  }, []);

  useEffect(() => {
    if (!isAuthenticated) return;
    fetchGuardrails();
    const iv = setInterval(fetchGuardrails, 6000);
    return () => clearInterval(iv);
  }, [fetchGuardrails, isAuthenticated]);

  const handleScanNow = async () => {
    try {
      const res = await api.ai.scanAll();
      toast.info("Autonomous Scan Triggered", res?.message || "14-pair market packet evaluation dispatched.");
    } catch (e: any) {
      toast.error("Scan Failed", e.message || String(e));
    }
  };

  const handleReconcileMT5 = async () => {
    try {
      const res = await api.ai.reconcileMT5();
      toast.success("MT5 Reconciled", res?.message || "All positions synchronized with MT5 deals.");
      store.fetchLiveSnapshot();
      fetchGuardrails();
    } catch (e: any) {
      toast.error("Reconcile Failed", e.message || String(e));
    }
  };

  // Global Keyboard shortcut listener for Ctrl+K Quick Command Palette
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setIsQuickSwitcherOpen((prev) => !prev);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, []);

  const handlePanicFlatten = async () => {
    try {
      const res = await store.panicFlatten();
      const closed = res?.positions_closed ?? 0;
      const errCount = Array.isArray(res?.errors) ? res.errors.length : 0;
      const msg =
        res?.message ||
        `Closed ${closed} position(s) across 14 pairs.${errCount > 0 ? ` (${errCount} error(s))` : ""}`;
      if (errCount > 0) {
        toast.error("Panic Flatten Partial Errors", msg);
      } else {
        toast.warning("Panic Flatten Executed", msg);
      }
    } catch (e: any) {
      toast.error("Panic Flatten Failed", e.message || String(e));
    }
  };

  const handleSwitchAccount = async (type: string, confirmToken?: string) => {
    try {
      await store.switchAccount(type, confirmToken);
      toast.success("Account Switched", `Switched to ${type} account successfully.`);
    } catch (e: any) {
      toast.error("Switch Account Failed", e.message || String(e));
      throw e;
    }
  };

  const handleSwitchMode = async (mode: string) => {
    try {
      await store.switchMode(mode);
      toast.info("Execution Mode Changed", `Execution mode set to ${mode}.`);
    } catch (e: any) {
      toast.error("Mode Change Failed", e.message || String(e));
    }
  };

  const activeInst = getInstrument(store.selectedSymbol);
  const activeSessionTag = guardrails?.active_session || getSymbolSession(store.selectedSymbol);
  const pairSched = store.pairSchedules[store.selectedSymbol];
  const nextScanSec = guardrails?.next_scan_seconds ?? pairSched?.next_scan_seconds ?? pairSched?.seconds_remaining ?? 180;

  if (!isAuthenticated) {
    return (
      <AuthGateScreen
        onAuthenticated={(tok, persistSession) => {
          setAuthToken(tok, persistSession);
          setIsAuthenticated(true);
        }}
      />
    );
  }

  return (
    <div className="h-[100dvh] w-full max-w-[100vw] bg-[#080c14] text-slate-100 flex flex-col font-sans selection:bg-cyan-500/30 overflow-hidden">
      {/* Tier-1 Persistent Top Command & Safety Header */}
      <TopCommandBar
        accountType={store.accountType}
        executionMode={store.executionMode}
        isMt5Connected={store.isMt5Connected}
        dbHealthy={store.dbHealthy}
        isWsConnected={store.isWsConnected}
        balance={store.balance}
        equity={store.equity}
        floatingPnl={store.floatingPnl}
        marginUsagePct={store.marginUsagePct}
        dailyDdPct={store.dailyDdPct}
        weeklyDdPct={store.weeklyDdPct}
        riskState={store.riskState}
        openExposureCount={guardrails?.open_positions_count ?? store.openPositions.length}
        onSwitchAccount={handleSwitchAccount}
        onSwitchMode={handleSwitchMode}
        onPanicFlatten={handlePanicFlatten}
        circuitBreakerStatus={guardrails?.circuit_breaker}
        openRiskPct={guardrails?.open_risk_pct}
        maxRiskPct={guardrails?.max_risk_pct ?? 2.0}
        liveSmallRiskPct={guardrails?.live_small_risk_pct ?? 0.1}
        paperTradingEnabled={paperTradingEnabled}
      />

      {/* Main App Container: Left Navigation Rail + Active Workspace View */}
      <div className="flex-1 flex overflow-hidden relative">
        {/* Persistent Collapsible Left Navigation Rail */}
        <LeftNavRail
          currentWorkspace={currentWorkspace}
          onSelectWorkspace={setCurrentWorkspace}
          isCollapsed={isRailCollapsed}
          onToggleCollapse={handleToggleRail}
          liveRulesCount={liveRulesCount}
          openPositionsCount={store.openPositions.length}
          isMt5Connected={store.isMt5Connected}
          dbHealthy={store.dbHealthy}
          isWsConnected={store.isWsConnected}
          eaHeartbeat={{
            ok: Object.values(store.quotes || {}).filter((q: any) => q?.ea_heartbeat_ok === true).length,
            total: Object.keys(store.quotes || {}).length,
          }}
          activeSession={activeSessionTag}
          nextScanSeconds={nextScanSec}
          onScanNow={handleScanNow}
          onReconcileMT5={handleReconcileMT5}
          onOpenQuickSwitcher={() => setIsQuickSwitcherOpen(true)}
          onOpenSettings={() => setIsSettingsOpen(true)}
        />

        {/* Center / Main Scrollable Content Area */}
        <main className="flex-1 overflow-y-auto overflow-x-hidden p-2.5 md:p-3.5 pb-mobile-nav bg-[#080c14] focus:outline-none">
          <ErrorBoundary>
            {/* Workspace 1: Terminal Cockpit */}
            {currentWorkspace === "COCKPIT" && (
              <CockpitTab
                selectedSymbol={store.selectedSymbol}
                selectedTimeframe={store.selectedTimeframe}
                isMt5Connected={store.isMt5Connected}
                executionMode={store.executionMode}
                openPositions={store.openPositions}
                pendingOrders={store.pendingOrders}
                plannedTrades={store.plannedTrades}
                pairSchedules={store.pairSchedules}
                quotes={store.quotes}
                equity={store.equity}
                balance={store.balance}
                onSelectSymbol={store.setSelectedSymbol}
                onSelectTimeframe={store.setSelectedTimeframe}
                onApproveCopilot={store.approveCopilot}
                onRejectCopilot={store.rejectCopilot}
              />
            )}

            {/* Workspace 2: Live Radar & Execution */}
            {currentWorkspace === "AI_SUPERVISOR" && (
              <AIBrainTab
                selectedSymbol={store.selectedSymbol}
                pairSchedules={store.pairSchedules}
                openPositionsCount={store.openPositions.length}
                openSymbols={store.openPositions.map((p) => p.symbol)}
                liveEquity={store.equity}
              />
            )}

            {/* Workspace 3: Trade Book & Forensics */}
            {currentWorkspace === "TRADE_BOOK" && (
              <TradeBookTab
                accountType={store.accountType}
                openPositionsCount={store.openPositions.length}
                openSymbols={store.openPositions.map((p) => p.symbol)}
                liveEquity={store.equity}
              />
            )}

            {/* Workspace 4: Strategy Lab */}
            {currentWorkspace === "STRATEGY_LAB" && (
              <StrategyLabTab selectedSymbol={store.selectedSymbol} />
            )}

            {/* Workspace 5: Rules & Learning (Single canonical home for live gate rules, scorecards & LLM guidance) */}
            {currentWorkspace === "RULES_LEARNING" && <RulesLearningTab />}

            {/* Workspace 6: Risk & Pair Settings */}
            {currentWorkspace === "RISK_SETTINGS" && (
              <RiskPairSettingsTab
                onOpenAdvancedSettings={() => setIsSettingsOpen(true)}
                isMt5Connected={store.isMt5Connected}
                dbHealthy={store.dbHealthy}
              />
            )}
          </ErrorBoundary>
        </main>
      </div>

      {/* Quick Command & Pair Palette Modal (Ctrl+K / ⌘K) */}
      <QuickSymbolSwitcher
        isOpen={isQuickSwitcherOpen}
        onClose={() => setIsQuickSwitcherOpen(false)}
        selectedSymbol={store.selectedSymbol}
        onSelectSymbol={store.setSelectedSymbol}
        onSelectWorkspace={setCurrentWorkspace}
        quotes={store.quotes}
      />

      {/* Advanced MT5 Broker & Database Settings Modal */}
      <SettingsModal
        isOpen={isSettingsOpen}
        onClose={() => {
          setIsSettingsOpen(false);
          fetchGuardrails();
        }}
        isMt5Connected={store.isMt5Connected}
        dbHealthy={store.dbHealthy}
      />
    </div>
  );
};

export const App: React.FC = () => {
  return (
    <ToastProvider>
      <AppContent />
    </ToastProvider>
  );
};
