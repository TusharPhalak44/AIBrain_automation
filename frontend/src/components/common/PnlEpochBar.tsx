import React, { useState, useEffect, useCallback } from "react";
import { RotateCcw, AlertTriangle, CheckCircle2, Loader2, X } from "lucide-react";
import { api } from "../../services/api";
import { fmtUsd } from "../../utils/format";
import { useToast } from "../Toast";

interface PnlEpochBarProps {
  openPositionsCount?: number;
  openSymbols?: string[];
  liveEquity?: number;
  scope?: "current" | "all_time";
  onScopeChange?: (scope: "current" | "all_time") => void;
  onResetComplete?: () => void;
}

export const PnlEpochBar: React.FC<PnlEpochBarProps> = ({
  openPositionsCount = 0,
  openSymbols = [],
  liveEquity = 0,
  scope: controlledScope,
  onScopeChange,
  onResetComplete,
}) => {
  const [internalScope, setInternalScope] = useState<"current" | "all_time">("current");
  const scope = controlledScope ?? internalScope;
  const setScope = (next: "current" | "all_time") => {
    setInternalScope(next);
    onScopeChange?.(next);
  };

  const [kpis, setKpis] = useState<any>(null);
  const [showModal, setShowModal] = useState(false);
  const [reason, setReason] = useState("Start Fresh P&L Epoch");
  const [isResetting, setIsResetting] = useState(false);
  const toast = useToast();

  const fetchKpis = useCallback(async () => {
    try {
      const data = await api.system.getKpis(scope);
      setKpis(data);
    } catch {
      // Ignore background fetch error
    }
  }, [scope]);

  useEffect(() => {
    fetchKpis();
  }, [fetchKpis]);

  useEffect(() => {
    const handler = (e: Event) => {
      if (scope !== "current") return;
      const detail = (e as CustomEvent).detail;
      if (!detail) return;
      setKpis((prev: any) => ({
        ...(prev || {}),
        net_pnl: detail.net_pnl ?? prev?.net_pnl ?? 0,
        win_rate_pct: detail.win_rate_pct ?? detail.win_rate ?? prev?.win_rate_pct ?? 0,
        profit_factor: detail.profit_factor ?? prev?.profit_factor ?? 0,
        total_trades: detail.total_trades ?? prev?.total_trades ?? 0,
        epoch_label: detail.active_epoch_label ?? prev?.epoch_label ?? "Epoch 1",
      }));
    };
    window.addEventListener("epoch-kpi-update", handler);
    return () => window.removeEventListener("epoch-kpi-update", handler);
  }, [scope]);

  const handleConfirmReset = async () => {
    setIsResetting(true);
    try {
      const hasOpen = openPositionsCount > 0 || openSymbols.length > 0;
      const res = await api.system.resetPnl({
        reason: reason.trim() || "Start Fresh P&L Epoch",
        force_with_open_positions: hasOpen,
      });
      toast.success(
        "P&L Epoch Reset",
        `Started ${res.epoch_label || "new epoch"} at $0.00 baseline (${fmtUsd(res.baseline_equity_usd)} equity).`
      );
      setShowModal(false);
      await fetchKpis();
      onResetComplete?.();
    } catch (e: any) {
      toast.error("Reset P&L Failed", e.message || String(e));
    } finally {
      setIsResetting(false);
    }
  };

  const netPnl = kpis?.net_pnl ?? 0;
  const totalTrades = kpis?.total_trades ?? 0;
  const winRate = kpis?.win_rate_pct ?? 0;
  const profitFactor = kpis?.profit_factor ?? 0;

  return (
    <>
      <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono">
        {/* Epoch Scope Pill */}
        <div className="inline-flex items-center bg-[#0b101b] p-0.5 rounded-lg border border-slate-800">
          <span className="px-2 text-[10px] text-slate-400 uppercase">Epoch:</span>
          <button
            type="button"
            onClick={() => setScope("current")}
            className={`px-2 py-0.5 rounded text-[10px] font-bold transition ${
              scope === "current"
                ? "bg-cyan-500/20 text-cyan-300 border border-cyan-500/40"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            Current
          </button>
          <button
            type="button"
            onClick={() => setScope("all_time")}
            className={`px-2 py-0.5 rounded text-[10px] font-bold transition ${
              scope === "all_time"
                ? "bg-indigo-500/20 text-indigo-300 border border-indigo-500/40"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            All-Time
          </button>
        </div>

        {/* Epoch KPI Summary Badge */}
        <div className="inline-flex items-center gap-2 px-2.5 py-1 rounded-lg bg-[#0b101b] border border-slate-800">
          <span className="text-slate-400 text-[10px]">
            {scope === "current" ? kpis?.epoch_label || "Epoch 1" : "All-Time"}:
          </span>
          <span
            className={`font-bold tabular-nums ${
              netPnl > 0 ? "text-emerald-400" : netPnl < 0 ? "text-rose-400" : "text-slate-300"
            }`}
          >
            {netPnl >= 0 ? `+${fmtUsd(netPnl)}` : fmtUsd(netPnl)}
          </span>
          <span className="text-slate-600">|</span>
          <span className="text-slate-300 tabular-nums">{totalTrades}T</span>
          <span className="text-slate-400 tabular-nums">WR {Number(winRate || 0).toFixed(0)}%</span>
          <span className="text-cyan-400 tabular-nums">PF {Number(profitFactor || 0).toFixed(2)}</span>
        </div>

        {/* Reset P&L / Start Fresh Button */}
        <button
          type="button"
          onClick={() => setShowModal(true)}
          className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-amber-950/50 hover:bg-amber-900/60 text-amber-300 border border-amber-700/50 text-[10px] font-bold transition"
          title="Non-destructively archive current epoch P&L and reset dashboard KPIs to $0.00"
        >
          <RotateCcw className="w-3 h-3" />
          <span>Reset P&L / Start Fresh</span>
        </button>
      </div>

      {/* Confirmation Modal */}
      {showModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-sm p-4">
          <div className="bg-[#0f1623] border border-slate-700 rounded-2xl max-w-md w-full p-5 shadow-2xl space-y-4 font-sans">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <div className="flex items-center gap-2">
                <RotateCcw className="w-5 h-5 text-amber-400" />
                <h3 className="text-sm font-bold text-white font-mono">
                  Reset P&amp;L Epoch (&quot;Start Fresh&quot;)
                </h3>
              </div>
              <button
                type="button"
                onClick={() => setShowModal(false)}
                className="text-slate-400 hover:text-white"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <p className="text-xs text-slate-300 leading-relaxed">
              This archives the current epoch&apos;s realized stats into{" "}
              <code className="text-cyan-400">pnl_epochs</code> and resets dashboard KPIs to{" "}
              <strong className="text-emerald-400">$0.00</strong> without deleting any historical
              rows in <code className="text-cyan-400">trade_ledger</code>.
            </p>

            {/* Current Epoch Snapshot */}
            <div className="bg-[#080c14] border border-slate-800 rounded-xl p-3 grid grid-cols-3 gap-2 text-center font-mono text-xs">
              <div>
                <div className="text-[10px] text-slate-500">Current Net P&amp;L</div>
                <div
                  className={`font-bold mt-0.5 ${
                    netPnl >= 0 ? "text-emerald-400" : "text-rose-400"
                  }`}
                >
                  {fmtUsd(netPnl)}
                </div>
              </div>
              <div>
                <div className="text-[10px] text-slate-500">Epoch Trades</div>
                <div className="font-bold text-white mt-0.5">{totalTrades}</div>
              </div>
              <div>
                <div className="text-[10px] text-slate-500">Live Equity</div>
                <div className="font-bold text-cyan-400 mt-0.5">{fmtUsd(liveEquity)}</div>
              </div>
            </div>

            {/* Open Positions Warning Banner */}
            {(openPositionsCount > 0 || openSymbols.length > 0) && (
              <div className="bg-amber-950/60 border border-amber-500/50 rounded-xl p-3 flex items-start gap-2.5 text-xs text-amber-200">
                <AlertTriangle className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" />
                <div>
                  <div className="font-bold text-amber-300">
                    Warning: {openPositionsCount || openSymbols.length} Open Position(s) Active
                  </div>
                  <div className="text-[11px] text-amber-200/80 mt-0.5">
                    {openSymbols.length > 0 ? `Symbols: ${openSymbols.join(", ")}. ` : ""}
                    When these open trades close, their realized P&amp;L will be attributed to the
                    new epoch.
                  </div>
                </div>
              </div>
            )}

            <div>
              <label className="block text-[10px] font-mono text-slate-400 uppercase mb-1">
                Reset Reason (Optional)
              </label>
              <input
                type="text"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                className="w-full bg-[#080c14] border border-slate-700 rounded-lg px-3 py-1.5 text-xs text-white focus:outline-none focus:border-cyan-500"
                placeholder="e.g., Deployed Short-Horizon Swing Upgrade"
              />
            </div>

            <div className="flex justify-end gap-2 pt-2 border-t border-slate-800">
              <button
                type="button"
                onClick={() => setShowModal(false)}
                className="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs font-semibold"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={isResetting}
                onClick={handleConfirmReset}
                className="px-3.5 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-400 text-slate-950 text-xs font-bold flex items-center gap-1.5 disabled:opacity-50"
              >
                {isResetting ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <CheckCircle2 className="w-3.5 h-3.5" />
                )}
                <span>Confirm Start Fresh</span>
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
};
