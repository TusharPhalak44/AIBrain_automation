import React, { useState } from "react";
import {
  LayoutDashboard,
  BrainCircuit,
  BookOpenCheck,
  FlaskConical,
  ShieldCheck,
  Sliders,
  ChevronLeft,
  ChevronRight,
  RefreshCw,
  Play,
  Globe,
  Clock,
  Command,
  MoreHorizontal,
  X,
} from "lucide-react";

export type NavWorkspace =
  | "COCKPIT"
  | "AI_SUPERVISOR"
  | "TRADE_BOOK"
  | "STRATEGY_LAB"
  | "RULES_LEARNING"
  | "RISK_SETTINGS";

interface LeftNavRailProps {
  currentWorkspace: NavWorkspace;
  onSelectWorkspace: (ws: NavWorkspace) => void;
  isCollapsed: boolean;
  onToggleCollapse: () => void;
  liveRulesCount?: number;
  openPositionsCount?: number;
  isMt5Connected?: boolean;
  dbHealthy?: boolean;
  isWsConnected?: boolean;
  /** EA (PairChartBot) heartbeat coverage across enabled pairs: ok / total */
  eaHeartbeat?: { ok: number; total: number };
  activeSession?: string;
  nextScanSeconds?: number;
  onScanNow?: () => Promise<any> | void;
  onReconcileMT5?: () => Promise<any> | void;
  onOpenQuickSwitcher?: () => void;
  onOpenSettings?: () => void;
}

export const LeftNavRail: React.FC<LeftNavRailProps> = ({
  currentWorkspace,
  onSelectWorkspace,
  isCollapsed,
  onToggleCollapse,
  liveRulesCount = 0,
  openPositionsCount = 0,
  isMt5Connected = false,
  dbHealthy = true,
  isWsConnected = false,
  eaHeartbeat,
  activeSession = "Tokyo / Asian",
  nextScanSeconds,
  onScanNow,
  onReconcileMT5,
  onOpenQuickSwitcher,
  onOpenSettings,
}) => {
  const [isReconciling, setIsReconciling] = useState(false);
  const [isScanningNow, setIsScanningNow] = useState(false);
  const [lastSyncedTime, setLastSyncedTime] = useState<string>("Just now");
  const [mobileMoreOpen, setMobileMoreOpen] = useState(false);

  const handleReconcileClick = async () => {
    if (!onReconcileMT5 || isReconciling) return;
    setIsReconciling(true);
    try {
      await onReconcileMT5();
      const now = new Date();
      setLastSyncedTime(
        now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
      );
    } finally {
      setIsReconciling(false);
    }
  };

  const handleScanNowClick = async () => {
    if (!onScanNow || isScanningNow) return;
    setIsScanningNow(true);
    try {
      await onScanNow();
    } finally {
      setTimeout(() => setIsScanningNow(false), 800);
    }
  };

  const formatCountdown = (sec?: number) => {
    if (sec === undefined || sec === null || sec < 0) return "--:--";
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${m.toString().padStart(2, "0")}:${s.toString().padStart(2, "0")}`;
  };

  const navItems = [
    {
      id: "COCKPIT" as NavWorkspace,
      label: "Terminal Cockpit",
      shortLabel: "Cockpit",
      icon: LayoutDashboard,
      description: "Live Chart, 14 Pairs & Order Ticket",
      badge: openPositionsCount > 0 ? `${openPositionsCount}` : undefined,
      badgeColor: "bg-indigo-500/20 text-indigo-300 border-indigo-500/30",
    },
    {
      id: "AI_SUPERVISOR" as NavWorkspace,
      label: "Live Radar & Execution",
      shortLabel: "Radar",
      icon: BrainCircuit,
      description: "Live Radar, Scanner & Prompts",
    },
    {
      id: "TRADE_BOOK" as NavWorkspace,
      label: "Trade Book & Forensics",
      shortLabel: "Trades",
      icon: BookOpenCheck,
      description: "Ledger, Audit Trail & Autopsies",
    },
    {
      id: "STRATEGY_LAB" as NavWorkspace,
      label: "Strategy Lab",
      shortLabel: "Lab",
      icon: FlaskConical,
      description: "Sandbox, Auto-Research & Promotion",
    },
    {
      id: "RULES_LEARNING" as NavWorkspace,
      label: "Rules & Learning",
      shortLabel: "Rules",
      icon: ShieldCheck,
      description: "Live Gate Rules, Edge & Guidance",
      badge: liveRulesCount > 0 ? `${liveRulesCount} LIVE` : undefined,
      badgeColor: "bg-emerald-500/20 text-emerald-300 border-emerald-500/30",
    },
    {
      id: "RISK_SETTINGS" as NavWorkspace,
      label: "Risk & Pair Settings",
      shortLabel: "Risk & Settings",
      icon: Sliders,
      description: "14 Pairs, Guardrails & Cache Hygiene",
    },
  ];

  const mobilePrimaryItems = navItems.slice(0, 4); // Cockpit, AI Brain, Trades, Lab & AI (+ More sheet = 5 items max)

  return (
    <>
    <aside
      className={`hidden md:flex transition-all duration-200 ease-in-out border-r border-slate-800/80 bg-[#0a0f19] flex-col justify-between shrink-0 select-none z-30 ${
        isCollapsed ? "w-16" : "w-56"
      }`}
    >
      {/* Top: Section Header & Workspace Navigation Items */}
      <div className="flex flex-col py-2.5 overflow-y-auto">
        {/* Workspace Group Label */}
        <div className="px-3.5 mb-2 flex items-center justify-between">
          {!isCollapsed ? (
            <span className="text-[10px] font-mono uppercase tracking-wider text-slate-500 font-semibold">
              Workspaces
            </span>
          ) : (
            <div className="w-full flex justify-center">
              <span className="w-4 h-0.5 bg-slate-800 rounded-full" />
            </div>
          )}
        </div>

        {/* Navigation Buttons List */}
        <nav className="space-y-1 px-2">
          {navItems.map((item) => {
            const Icon = item.icon;
            const isActive = currentWorkspace === item.id;

            return (
              <button
                key={item.id}
                onClick={() => onSelectWorkspace(item.id)}
                title={isCollapsed ? `${item.label} — ${item.description}` : undefined}
                className={`w-full flex items-center rounded-xl transition-all group relative text-left ${
                  isCollapsed ? "justify-center p-2.5" : "px-3 py-2.5 gap-3"
                } ${
                  isActive
                    ? "bg-cyan-500/15 text-cyan-300 font-bold border border-cyan-500/30 shadow-[0_0_14px_rgba(6,182,212,0.15)]"
                    : "text-slate-400 hover:text-slate-200 hover:bg-slate-800/40 border border-transparent"
                }`}
              >
                {isActive && (
                  <span className="absolute left-0 top-2 bottom-2 w-1 bg-cyan-400 rounded-r shadow-[0_0_8px_rgba(6,182,212,0.8)]" />
                )}

                <Icon
                  className={`shrink-0 transition-transform ${
                    isCollapsed ? "w-5 h-5" : "w-4 h-4"
                  } ${
                    isActive
                      ? "text-cyan-400 scale-105"
                      : "text-slate-400 group-hover:text-slate-200"
                  }`}
                />

                {!isCollapsed && (
                  <div className="flex-1 min-w-0 flex items-center justify-between">
                    <div className="truncate">
                      <div className="text-xs tracking-tight truncate leading-tight font-mono">
                        {item.label}
                      </div>
                      <div className="text-[9px] text-slate-500 truncate leading-tight font-sans mt-0.5">
                        {item.description}
                      </div>
                    </div>

                    {item.badge && (
                      <span
                        className={`text-[9px] font-mono px-1.5 py-0.5 rounded-md border font-bold shrink-0 ml-1.5 ${item.badgeColor}`}
                      >
                        {item.badge}
                      </span>
                    )}
                  </div>
                )}

                {isCollapsed && (
                  <div className="absolute left-full ml-2 px-2.5 py-1.5 bg-[#0f1623] border border-slate-700 rounded-lg text-xs font-mono text-white opacity-0 group-hover:opacity-100 pointer-events-none transition-opacity whitespace-nowrap shadow-xl z-50">
                    <div className="font-bold text-cyan-300">{item.label}</div>
                    <div className="text-[10px] text-slate-400 font-sans">{item.description}</div>
                    {item.badge && (
                      <div className="mt-1 text-[9px] text-emerald-400 font-mono font-bold">
                        {item.badge}
                      </div>
                    )}
                  </div>
                )}
              </button>
            );
          })}
        </nav>
      </div>

      {/* Bottom: Quick Controls (Above Status), Telemetry Signals & Collapse Toggle */}
      <div className="p-2 border-t border-slate-800/80 bg-[#070b13]/70 space-y-2">
        {/* Quick Controls & Scanner Actions moved from Header */}
        {!isCollapsed ? (
          <div className="p-2 rounded-lg bg-[#0b101b] border border-slate-800/80 space-y-2">
            {/* Active Session & Scan Countdown */}
            <div className="flex items-center justify-between text-[10px] font-mono">
              <span
                className="flex items-center gap-1.5 text-indigo-300 truncate max-w-[125px]"
                title={`Active Market Session: ${activeSession}`}
              >
                <Globe className="w-3 h-3 text-indigo-400 shrink-0" />
                <span className="truncate">{activeSession}</span>
              </span>
              <span
                className="flex items-center gap-1 text-cyan-300 font-bold tabular-nums shrink-0"
                title="Countdown to next autonomous scan"
              >
                <Clock className="w-3 h-3 text-cyan-400" />
                <span>{formatCountdown(nextScanSeconds)}</span>
              </span>
            </div>

            {/* Primary Quick Action Buttons: Scan Now + Sync MT5 */}
            <div className="grid grid-cols-2 gap-1.5">
              {onScanNow && (
                <button
                  onClick={handleScanNowClick}
                  disabled={isScanningNow}
                  className="flex items-center justify-center gap-1 py-1.5 px-2 rounded-md bg-cyan-500/15 hover:bg-cyan-500/25 text-cyan-300 border border-cyan-500/30 font-mono text-[10px] font-bold transition disabled:opacity-50"
                  title="Force immediate scan across all enabled pairs"
                >
                  <Play className={`w-3 h-3 shrink-0 ${isScanningNow ? "animate-spin" : ""}`} />
                  <span>{isScanningNow ? "Scanning" : "Scan Now"}</span>
                </button>
              )}

              {onReconcileMT5 && (
                <button
                  onClick={handleReconcileClick}
                  disabled={isReconciling}
                  className="flex items-center justify-center gap-1 py-1.5 px-2 rounded-md bg-[#0f1623] hover:bg-[#162032] text-slate-300 hover:text-cyan-300 border border-slate-800 font-mono text-[10px] font-bold transition disabled:opacity-50"
                  title={`Sync & Reconcile MT5 deals (Last synced: ${lastSyncedTime})`}
                >
                  <RefreshCw
                    className={`w-3 h-3 text-cyan-400 shrink-0 ${isReconciling ? "animate-spin" : ""}`}
                  />
                  <span>Sync MT5</span>
                </button>
              )}
            </div>

            {/* Utility Row: Quick Pair Switcher (Ctrl+K) + Settings */}
            <div className="grid grid-cols-2 gap-1.5">
              {onOpenQuickSwitcher && (
                <button
                  onClick={onOpenQuickSwitcher}
                  className="flex items-center justify-center gap-1 py-1 px-2 rounded-md bg-[#0f1623] hover:bg-[#162032] text-slate-300 hover:text-white border border-slate-800 font-mono text-[10px] transition"
                  title="Quick Pair & Workspace Switcher (Ctrl+K)"
                >
                  <Command className="w-3 h-3 text-cyan-400 shrink-0" />
                  <span>Pair ⌘K</span>
                </button>
              )}

              {onOpenSettings && (
                <button
                  onClick={onOpenSettings}
                  className="flex items-center justify-center gap-1 py-1 px-2 rounded-md bg-[#0f1623] hover:bg-[#162032] text-slate-300 hover:text-white border border-slate-800 font-mono text-[10px] transition"
                  title="Open Settings & Broker Profiles"
                >
                  <Sliders className="w-3 h-3 text-slate-400 shrink-0" />
                  <span>Settings</span>
                </button>
              )}
            </div>
          </div>
        ) : (
          <div className="flex flex-col items-center gap-1.5 pb-1 border-b border-slate-800/60">
            {onScanNow && (
              <button
                onClick={handleScanNowClick}
                disabled={isScanningNow}
                title={`Scan Now (Next: ${formatCountdown(nextScanSeconds)})`}
                className="p-2 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 text-cyan-300 border border-cyan-500/30 transition disabled:opacity-50"
              >
                <Play className={`w-3.5 h-3.5 ${isScanningNow ? "animate-spin" : ""}`} />
              </button>
            )}
            {onReconcileMT5 && (
              <button
                onClick={handleReconcileClick}
                disabled={isReconciling}
                title={`Sync MT5 (Last: ${lastSyncedTime})`}
                className="p-2 rounded-lg bg-[#0f1623] hover:bg-[#162032] text-cyan-400 border border-slate-800 transition disabled:opacity-50"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${isReconciling ? "animate-spin" : ""}`} />
              </button>
            )}
            {onOpenQuickSwitcher && (
              <button
                onClick={onOpenQuickSwitcher}
                title="Quick Pair Switcher (Ctrl+K)"
                className="p-2 rounded-lg bg-[#0f1623] hover:bg-[#162032] text-slate-300 border border-slate-800 transition"
              >
                <Command className="w-3.5 h-3.5 text-cyan-400" />
              </button>
            )}
            {onOpenSettings && (
              <button
                onClick={onOpenSettings}
                title="Broker & System Settings"
                className="p-2 rounded-lg bg-[#0f1623] hover:bg-[#162032] text-slate-300 border border-slate-800 transition"
              >
                <Sliders className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        )}

        {/* Connection Pulse Strip (MT5, MySQL, 1s Telemetry) */}
        {!isCollapsed ? (
          <div className="p-2 rounded-lg bg-[#0b101b] border border-slate-800/80 text-[10px] font-mono text-slate-400 space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="flex items-center gap-1.5">
                <span
                  className={`w-2 h-2 rounded-full ${
                    isMt5Connected ? "bg-emerald-400 animate-pulse" : "bg-rose-500"
                  }`}
                />
                <span className="text-slate-300">MT5 Bridge</span>
              </span>
              <span className={isMt5Connected ? "text-emerald-400 font-bold" : "text-rose-400"}>
                {isMt5Connected ? "LIVE" : "OFFLINE"}
              </span>
            </div>

            <div className="flex items-center justify-between">
              <span className="flex items-center gap-1.5">
                <span
                  className={`w-2 h-2 rounded-full ${
                    dbHealthy ? "bg-emerald-400" : "bg-rose-500"
                  }`}
                />
                <span className="text-slate-300">MySQL V2</span>
              </span>
              <span className={dbHealthy ? "text-emerald-400 font-bold" : "text-rose-400"}>
                {dbHealthy ? "ONLINE" : "OFFLINE"}
              </span>
            </div>

            <div className="flex items-center justify-between">
              <span className="flex items-center gap-1.5">
                <span
                  className={`w-2 h-2 rounded-full ${
                    isWsConnected ? "bg-cyan-400 animate-ping" : "bg-amber-500"
                  }`}
                />
                <span className="text-slate-300">1s Telemetry</span>
              </span>
              <span className={isWsConnected ? "text-cyan-400" : "text-amber-400"}>
                {isWsConnected ? "ACTIVE" : "STANDBY"}
              </span>
            </div>
            {eaHeartbeat && eaHeartbeat.total > 0 ? (
              <div
                className="flex items-center justify-between"
                title="PairChartBot EA must be attached to each traded chart (exact symbol, e.g. GOLD#) to protect its positions."
              >
                <span className="flex items-center gap-1.5">
                  <span
                    className={`w-2 h-2 rounded-full ${
                      eaHeartbeat.ok === eaHeartbeat.total ? "bg-emerald-400" : eaHeartbeat.ok > 0 ? "bg-amber-500" : "bg-rose-500"
                    }`}
                  />
                  <span className="text-slate-300">EA Backstop</span>
                </span>
                <span
                  className={
                    eaHeartbeat.ok === eaHeartbeat.total ? "text-emerald-400" : eaHeartbeat.ok > 0 ? "text-amber-400" : "text-rose-400"
                  }
                >
                  {eaHeartbeat.ok}/{eaHeartbeat.total}
                </span>
              </div>
            ) : null}
          </div>
        ) : (
          <div className="flex flex-col items-center gap-1.5 py-1">
            <span
              title={`MT5 Bridge: ${isMt5Connected ? "Connected" : "Offline"}`}
              className={`w-2 h-2 rounded-full ${
                isMt5Connected ? "bg-emerald-400 animate-pulse" : "bg-rose-500"
              }`}
            />
            <span
              title={`MySQL: ${dbHealthy ? "Healthy" : "Error"}`}
              className={`w-2 h-2 rounded-full ${dbHealthy ? "bg-emerald-400" : "bg-rose-500"}`}
            />
            <span
              title={`WebSocket: ${isWsConnected ? "Connected" : "Disconnected"}`}
              className={`w-2 h-2 rounded-full ${
                isWsConnected ? "bg-cyan-400 animate-ping" : "bg-amber-500"
              }`}
            />
          </div>
        )}

        {/* Collapse / Expand Toggle Button */}
        <button
          onClick={onToggleCollapse}
          className="w-full flex items-center justify-center gap-2 p-2 rounded-lg bg-slate-900/80 hover:bg-slate-800 text-slate-400 hover:text-white border border-slate-800 text-[11px] font-mono transition"
          title={isCollapsed ? "Expand Navigation Rail (w-56)" : "Collapse Navigation Rail (w-16)"}
        >
          {isCollapsed ? (
            <ChevronRight className="w-4 h-4 text-cyan-400" />
          ) : (
            <>
              <ChevronLeft className="w-4 h-4 text-cyan-400" />
              <span>Collapse Sidebar</span>
            </>
          )}
        </button>
      </div>
    </aside>

    {/* Mobile Bottom Tab Bar (< md, max 5 items: 4 primary + More sheet, min 44px tap targets) */}
    <nav
      aria-label="Mobile Navigation"
      className="md:hidden fixed bottom-0 inset-x-0 z-40 bg-[#0a0f19]/95 backdrop-blur-md border-t border-slate-800/90 safe-bottom"
    >
      <div className="grid grid-cols-5 h-14">
        {mobilePrimaryItems.map((item) => {
          const Icon = item.icon;
          const isActive = currentWorkspace === item.id;
          return (
            <button
              key={item.id}
              onClick={() => {
                setMobileMoreOpen(false);
                onSelectWorkspace(item.id);
              }}
              className={`min-h-[44px] flex flex-col items-center justify-center gap-0.5 text-[10px] font-mono relative transition ${
                isActive ? "text-cyan-400 font-bold" : "text-slate-400 active:text-slate-200"
              }`}
            >
              {isActive && <span className="absolute top-0 inset-x-3 h-0.5 bg-cyan-400 rounded-b" />}
              <div className="relative">
                <Icon className="w-5 h-5" />
                {item.id === "COCKPIT" && openPositionsCount > 0 && (
                  <span className="absolute -top-1 -right-2 px-1 min-w-[14px] text-[9px] rounded-full bg-indigo-500 text-white font-bold leading-tight text-center">
                    {openPositionsCount}
                  </span>
                )}
              </div>
              <span className="truncate max-w-[68px]">{item.shortLabel}</span>
            </button>
          );
        })}

        <button
          onClick={() => setMobileMoreOpen((v) => !v)}
          className={`min-h-[44px] flex flex-col items-center justify-center gap-0.5 text-[10px] font-mono relative transition ${
            mobileMoreOpen || currentWorkspace === "RISK_SETTINGS"
              ? "text-cyan-400 font-bold"
              : "text-slate-400 active:text-slate-200"
          }`}
        >
          <MoreHorizontal className="w-5 h-5" />
          <span>More</span>
        </button>
      </div>
    </nav>

    {/* Mobile "More" Bottom Sheet */}
    {mobileMoreOpen && (
      <div className="md:hidden fixed inset-0 z-50 bg-black/75 backdrop-blur-xs flex items-end" onClick={() => setMobileMoreOpen(false)}>
        <div
          className="w-full bg-[#0f1623] border-t border-slate-700 rounded-t-2xl p-4 pb-6 safe-bottom space-y-3 max-h-[80dvh] overflow-y-auto"
          onClick={(e) => e.stopPropagation()}
        >
          <div className="flex items-center justify-between border-b border-slate-800 pb-2.5">
            <span className="text-xs font-mono font-bold text-white uppercase tracking-wider">More Controls &amp; Status</span>
            <button
              onClick={() => setMobileMoreOpen(false)}
              className="min-h-[44px] min-w-[44px] flex items-center justify-center text-slate-400 hover:text-white rounded-lg"
            >
              <X className="w-5 h-5" />
            </button>
          </div>

          <button
            onClick={() => {
              onSelectWorkspace("RULES_LEARNING");
              setMobileMoreOpen(false);
            }}
            className="w-full min-h-[44px] flex items-center justify-between gap-3 px-3.5 py-2.5 rounded-xl bg-slate-900 border border-slate-800 text-left text-xs font-mono font-bold text-slate-100"
          >
            <span className="flex items-center gap-3">
              <ShieldCheck className="w-4 h-4 text-emerald-400" />
              <span>Rules &amp; Learning Engine</span>
            </span>
            {liveRulesCount > 0 && (
              <span className="text-[10px] px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/30">
                {liveRulesCount} LIVE
              </span>
            )}
          </button>

          <button
            onClick={() => {
              onSelectWorkspace("RISK_SETTINGS");
              setMobileMoreOpen(false);
            }}
            className="w-full min-h-[44px] flex items-center gap-3 px-3.5 py-2.5 rounded-xl bg-slate-900 border border-slate-800 text-left text-xs font-mono font-bold text-slate-100"
          >
            <Sliders className="w-4 h-4 text-cyan-400" />
            <span>Risk &amp; Pair Settings Matrix</span>
          </button>

          <div className="grid grid-cols-2 gap-2">
            {onScanNow && (
              <button
                onClick={async () => {
                  await handleScanNowClick();
                  setMobileMoreOpen(false);
                }}
                className="min-h-[44px] flex items-center justify-center gap-2 px-3 py-2 rounded-xl bg-cyan-500/15 border border-cyan-500/30 text-cyan-300 text-xs font-mono font-bold"
              >
                <Play className="w-4 h-4" />
                <span>Scan Now</span>
              </button>
            )}
            {onReconcileMT5 && (
              <button
                onClick={async () => {
                  await handleReconcileClick();
                  setMobileMoreOpen(false);
                }}
                className="min-h-[44px] flex items-center justify-center gap-2 px-3 py-2 rounded-xl bg-slate-900 border border-slate-800 text-slate-200 text-xs font-mono font-bold"
              >
                <RefreshCw className="w-4 h-4 text-cyan-400" />
                <span>Sync MT5</span>
              </button>
            )}
            {onOpenQuickSwitcher && (
              <button
                onClick={() => {
                  setMobileMoreOpen(false);
                  onOpenQuickSwitcher();
                }}
                className="min-h-[44px] flex items-center justify-center gap-2 px-3 py-2 rounded-xl bg-slate-900 border border-slate-800 text-slate-200 text-xs font-mono font-bold"
              >
                <Command className="w-4 h-4 text-cyan-400" />
                <span>Switch Pair</span>
              </button>
            )}
            {onOpenSettings && (
              <button
                onClick={() => {
                  setMobileMoreOpen(false);
                  onOpenSettings();
                }}
                className="min-h-[44px] flex items-center justify-center gap-2 px-3 py-2 rounded-xl bg-slate-900 border border-slate-800 text-slate-200 text-xs font-mono font-bold"
              >
                <Sliders className="w-4 h-4 text-slate-400" />
                <span>Portal Config</span>
              </button>
            )}
          </div>

          <div className="p-3 rounded-xl bg-[#080c14] border border-slate-800 text-[11px] font-mono space-y-1.5">
            <div className="flex justify-between text-slate-400">
              <span>Session / Next Scan</span>
              <span className="text-cyan-300">{activeSession} ({formatCountdown(nextScanSeconds)})</span>
            </div>
            <div className="flex justify-between text-slate-400">
              <span>MT5 Bridge</span>
              <span className={isMt5Connected ? "text-emerald-400 font-bold" : "text-rose-400"}>
                {isMt5Connected ? "LIVE" : "OFFLINE"}
              </span>
            </div>
            <div className="flex justify-between text-slate-400">
              <span>MySQL V2 / Telemetry</span>
              <span className={dbHealthy ? "text-emerald-400 font-bold" : "text-rose-400"}>
                {dbHealthy ? "ONLINE" : "OFFLINE"} · {isWsConnected ? "WS OK" : "STANDBY"}
              </span>
            </div>
          </div>
        </div>
      </div>
    )}
    </>
  );
};
