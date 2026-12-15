import React, { useEffect, useState } from "react";
import { RefreshCw, ShieldAlert, Trophy, Trash2, ArrowUpCircle, ShieldCheck, X } from "lucide-react";
import { api } from "../../services/api";
import { INSTRUMENTS } from "../../constants/instruments";
import { fmtPf } from "../../utils/format";
import { useToast } from "../Toast";

interface LeaderboardItem {
  combination_id: number;
  combo_hash: string;
  strategy_id: string;
  symbol: string;
  signal_tf: string;
  trigger_tf: string;
  htf_filter: string;
  session_window: string;
  status: string;
  status_reason?: string | null;
  approved_by?: string | null;
  approved_at_utc?: string | null;
  score: number;
  rank?: number | null;
  evidence_trades?: number;
  insufficient_evidence?: boolean;
  evidence_status?: string;
  can_promote?: boolean;
  is_active_live?: boolean;
  exit_profile?: Record<string, any>;
  wf_oos_result?: Record<string, any> | null;
  stress_result?: Record<string, any> | null;
  holdout_result?: Record<string, any> | null;
  oos_curve_preview?: Array<{ time: string; equity: number; cum_r: number }>;
}

const MiniSparkline: React.FC<{ points?: Array<{ cum_r: number }> }> = ({ points }) => {
  if (!points || points.length < 2) {
    return <span className="text-[10px] font-mono text-slate-500">No curve</span>;
  }
  const vals = points.map((p) => Number(p.cum_r || 0));
  const minV = Math.min(...vals);
  const maxV = Math.max(...vals);
  const span = maxV - minV || 1;
  const w = 96;
  const h = 24;
  const poly = vals
    .map((v, i) => {
      const x = (i / (vals.length - 1)) * w;
      const y = h - ((v - minV) / span) * (h - 4) - 2;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const color = vals[vals.length - 1] >= 0 ? "#34D399" : "#F87171";
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="w-24 h-6 overflow-visible">
      <polyline fill="none" stroke={color} strokeWidth="1.75" points={poly} />
    </svg>
  );
};

export const StrategyLeaderboardPanel: React.FC = () => {
  const toast = useToast();
  const [items, setItems] = useState<LeaderboardItem[]>([]);
  const [runs, setRuns] = useState<any[]>([]);
  const [loading, setLoading] = useState(false);
  const [evaluating, setEvaluating] = useState(false);

  const [symbol, setSymbol] = useState("");
  const [tf, setTf] = useState("");
  const [session, setSession] = useState("");
  const [status, setStatus] = useState("");

  // Phase 5 Manual Promotion Modal State
  const [promoteTargetItem, setPromoteTargetItem] = useState<LeaderboardItem | null>(null);
  const [eligibility, setEligibility] = useState<any | null>(null);
  const [operatorName, setOperatorName] = useState("Tushar");
  const [confirmationInput, setConfirmationInput] = useState("");
  const [promoteReason, setPromoteReason] = useState("");
  const [submittingPromote, setSubmittingPromote] = useState(false);

  const fetchAll = async () => {
    setLoading(true);
    try {
      const [lb, rn] = await Promise.all([
        api.factory.getLeaderboard({
          symbol: symbol || undefined,
          signal_tf: tf || undefined,
          session_window: session || undefined,
          status: status || undefined,
        }),
        api.factory.getRuns(10),
      ]);
      setItems(Array.isArray(lb?.items) ? lb.items : []);
      setRuns(Array.isArray(rn?.runs) ? rn.runs : []);
    } catch (e: any) {
      toast.error("Leaderboard Load Failed", e?.message || String(e));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchAll();
  }, [symbol, tf, session, status]);

  const handleRetire = async (id: number) => {
    try {
      await api.factory.retire(id, "Retired from Strategy Leaderboard UI");
      toast.success("Combination Retired", `Combination #${id} marked RETIRED.`);
      await fetchAll();
    } catch (e: any) {
      toast.error("Retire Failed", e?.message || String(e));
    }
  };

  const handleRunDemotionCheck = async () => {
    setEvaluating(true);
    try {
      const res = await api.factory.evaluateLifecycle();
      const demCount = (res?.demotions || []).length;
      const propCount = (res?.promotion_proposals || []).length;
      toast.success(
        "Lifecycle Audit Complete",
        `Checked ${res?.combinations_checked ?? 0} combos · ${demCount} auto-demotion(s) · ${propCount} manual promotion proposal(s) (0 auto-promotions).`
      );
      await fetchAll();
    } catch (e: any) {
      toast.error("Lifecycle Check Failed", e?.message || String(e));
    } finally {
      setEvaluating(false);
    }
  };

  const openPromoteModal = async (item: LeaderboardItem) => {
    setPromoteTargetItem(item);
    setEligibility(null);
    setConfirmationInput("");
    setPromoteReason("");
    try {
      const el = await api.factory.getEligibility(item.combination_id);
      setEligibility(el);
    } catch (e: any) {
      toast.error("Eligibility Check Failed", e?.message || String(e));
      setPromoteTargetItem(null);
    }
  };

  const submitManualPromotion = async () => {
    if (!promoteTargetItem || !eligibility?.next_stage) return;
    setSubmittingPromote(true);
    try {
      const res = await api.factory.promote(promoteTargetItem.combination_id, {
        target_status: eligibility.next_stage,
        approved_by: operatorName.trim(),
        manual_approval: true,
        confirmation_text: confirmationInput.trim() || undefined,
        reason: promoteReason.trim() || undefined,
      });
      toast.success(
        "Manual Promotion Approved",
        `Combination #${res.combination_id} promoted ${res.from_status} -> ${res.status} by ${res.approved_by}.`
      );
      setPromoteTargetItem(null);
      setEligibility(null);
      await fetchAll();
    } catch (e: any) {
      toast.error("Promotion Blocked", e?.message || String(e));
    } finally {
      setSubmittingPromote(false);
    }
  };

  const badgeClass = (st: string) => {
    switch (st) {
      case "LIVE":
        return "bg-emerald-500/25 text-emerald-200 border-emerald-400/60";
      case "LIVE_SMALL":
        return "bg-cyan-500/20 text-cyan-200 border-cyan-400/50";
      case "DEMO":
        return "bg-blue-500/20 text-blue-200 border-blue-400/50";
      case "SHADOW":
        return "bg-indigo-500/20 text-indigo-200 border-indigo-400/50";
      case "BACKTEST_PASSED":
        return "bg-emerald-500/15 text-emerald-300 border-emerald-500/40";
      case "PROBATION":
        return "bg-amber-500/20 text-amber-200 border-amber-400/50";
      case "RETIRED":
        return "bg-slate-700/40 text-slate-400 border-slate-600";
      case "INSUFFICIENT_DATA":
        return "bg-amber-500/15 text-amber-300 border-amber-500/40";
      default:
        return "bg-rose-500/15 text-rose-300 border-rose-500/40";
    }
  };

  return (
    <div className="space-y-4">
      <div className="bg-[#121824] border border-slate-800 rounded-xl p-3 flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-1.5 text-emerald-400 font-bold mr-2">
            <Trophy className="w-4 h-4" />
            <span>Strategy Factory Leaderboard</span>
          </div>
          <select
            value={symbol}
            onChange={(e) => setSymbol(e.target.value)}
            className="bg-slate-900 border border-slate-800 text-slate-200 rounded-lg px-2.5 py-1.5 font-mono"
          >
            <option value="">All Symbols (14)</option>
            {INSTRUMENTS.map((inst) => (
              <option key={inst.symbol} value={inst.symbol}>
                {inst.symbol}
              </option>
            ))}
          </select>
          <select
            value={tf}
            onChange={(e) => setTf(e.target.value)}
            className="bg-slate-900 border border-slate-800 text-slate-200 rounded-lg px-2.5 py-1.5 font-mono"
          >
            <option value="">All Timeframes</option>
            <option value="M5">M5</option>
            <option value="M15">M15</option>
            <option value="H1">H1</option>
            <option value="H4">H4</option>
          </select>
          <select
            value={session}
            onChange={(e) => setSession(e.target.value)}
            className="bg-slate-900 border border-slate-800 text-slate-200 rounded-lg px-2.5 py-1.5 font-mono"
          >
            <option value="">All Sessions</option>
            <option value="ALL">ALL</option>
            <option value="LONDON">LONDON</option>
            <option value="NY">NY</option>
            <option value="LONDON_NY_OVERLAP">OVERLAP</option>
          </select>
          <select
            value={status}
            onChange={(e) => setStatus(e.target.value)}
            className="bg-slate-900 border border-slate-800 text-slate-200 rounded-lg px-2.5 py-1.5 font-mono"
          >
            <option value="">All Statuses</option>
            <option value="BACKTEST_PASSED">BACKTEST_PASSED</option>
            <option value="SHADOW">SHADOW</option>
            <option value="DEMO">DEMO</option>
            <option value="LIVE_SMALL">LIVE_SMALL</option>
            <option value="LIVE">LIVE</option>
            <option value="PROBATION">PROBATION</option>
            <option value="REJECTED">REJECTED</option>
            <option value="INSUFFICIENT_DATA">INSUFFICIENT_DATA</option>
            <option value="RETIRED">RETIRED</option>
          </select>
        </div>
        <div className="flex items-center gap-2">
          <span className="inline-flex items-center gap-1 text-[11px] font-mono text-amber-300 bg-amber-950/40 border border-amber-500/30 rounded-lg px-2 py-1">
            <ShieldAlert className="w-3.5 h-3.5" />
            Demotion Auto · Promotion Manual Only
          </span>
          <button
            onClick={handleRunDemotionCheck}
            disabled={evaluating}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg bg-amber-600/20 hover:bg-amber-600/30 border border-amber-500/40 text-amber-200 font-mono"
          >
            <ShieldCheck className="w-3.5 h-3.5" />
            {evaluating ? "Auditing..." : "Audit Demotions"}
          </button>
          <button
            onClick={fetchAll}
            disabled={loading}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 font-mono"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
        </div>
      </div>

      <div className="bg-[#121824] border border-slate-800 rounded-xl overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="bg-slate-950/70 text-slate-400 font-mono uppercase text-[10px] border-b border-slate-800">
            <tr>
              <th className="px-3 py-2.5">Combo / Strategy</th>
              <th className="px-3 py-2.5">Symbol / TF / Sess</th>
              <th className="px-3 py-2.5">Score</th>
              <th className="px-3 py-2.5">WF OOS (N / E[R] / 95% CI)</th>
              <th className="px-3 py-2.5">DSR / FDR q</th>
              <th className="px-3 py-2.5">Stress (1.5x/2x)</th>
              <th className="px-3 py-2.5">Holdout (1-Shot)</th>
              <th className="px-3 py-2.5">OOS Curve</th>
              <th className="px-3 py-2.5">Status / Audit</th>
              <th className="px-3 py-2.5 text-right">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70 font-mono">
            {items.length === 0 ? (
              <tr>
                <td colSpan={10} className="px-4 py-8 text-center text-slate-500">
                  No Strategy Factory combinations found for the selected filters.
                </td>
              </tr>
            ) : (
              items.map((it) => {
                const wf = it.wf_oos_result;
                const st = it.stress_result;
                const ho = it.holdout_result;
                const insuff = Boolean(it.insufficient_evidence) || (it.evidence_trades !== undefined && it.evidence_trades < 100);
                const canOpenPromote =
                  !insuff &&
                  ["BACKTEST_PASSED", "VALIDATED", "SHADOW", "DEMO", "LIVE_SMALL", "PROBATION"].includes(it.status);
                return (
                  <tr key={it.combination_id} className="hover:bg-slate-900/50">
                    <td className="px-3 py-2.5">
                      <div className="flex items-center gap-1.5">
                        {it.rank ? (
                          <span className="text-[10px] font-bold text-cyan-400">#{it.rank}</span>
                        ) : (
                          <span className="text-[10px] font-bold text-slate-500">UNRANKED</span>
                        )}
                        <span className="text-slate-100 font-bold">{it.strategy_id}</span>
                      </div>
                      <div className="text-[10px] text-slate-500">
                        #{it.combination_id} · {it.combo_hash.slice(0, 10)} · {it.exit_profile?.trail_mode || "HWM_TIERS"}
                      </div>
                    </td>
                    <td className="px-3 py-2.5 text-slate-300">
                      {it.symbol} · {it.signal_tf} · {it.session_window}
                    </td>
                    <td className="px-3 py-2.5 font-bold">
                      {insuff ? (
                        <span className="px-1.5 py-0.5 rounded bg-amber-950/70 border border-amber-700/60 text-amber-300 text-[9px] font-bold">
                          INSUFFICIENT EVIDENCE
                        </span>
                      ) : (
                        <span className="text-cyan-300">{it.score.toFixed(3)}</span>
                      )}
                    </td>
                    <td className="px-3 py-2.5">
                      {wf ? (
                        <div>
                          <span className="text-slate-200">{wf.trades}t</span> ·{" "}
                          <span className={wf.expectancy_r > 0 ? "text-emerald-400" : "text-rose-400"}>
                            {Number(wf.expectancy_r).toFixed(3)}R
                          </span>
                          <div className="text-[10px] text-slate-500">
                            CI [{Number(wf.expectancy_ci_low).toFixed(3)}, {Number(wf.expectancy_ci_high).toFixed(3)}] · MC95{" "}
                            {Number(wf.mc_dd95_r).toFixed(1)}R
                          </div>
                        </div>
                      ) : (
                        <span className="text-slate-500">—</span>
                      )}
                    </td>
                    <td className="px-3 py-2.5">
                      {wf ? (
                        <div>
                          <div>DSR {Number(wf.deflated_sharpe).toFixed(3)}</div>
                          <div className="text-[10px] text-slate-500">q={Number(wf.fdr_q).toFixed(4)}</div>
                        </div>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="px-3 py-2.5">
                      {st ? (
                        <span className={st.passed ? "text-emerald-400" : "text-rose-400"}>
                          {Number(st.expectancy_r).toFixed(3)}R (PF {fmtPf(st.profit_factor)})
                        </span>
                      ) : (
                        <span className="text-slate-500">Not reached</span>
                      )}
                    </td>
                    <td className="px-3 py-2.5">
                      {ho ? (
                        <span className={ho.passed ? "text-emerald-400" : "text-rose-400"}>
                          {ho.trades}t · {Number(ho.expectancy_r).toFixed(3)}R (PF {fmtPf(ho.profit_factor)})
                        </span>
                      ) : (
                        <span className="text-slate-500">Sealed</span>
                      )}
                    </td>
                    <td className="px-3 py-2.5">
                      <MiniSparkline points={it.oos_curve_preview} />
                    </td>
                    <td className="px-3 py-2.5">
                      <span className={`px-2 py-0.5 rounded border text-[10px] font-bold ${badgeClass(it.status)}`}>
                        {it.status}
                      </span>
                      {it.approved_by && (
                        <div className="text-[10px] text-slate-500 mt-0.5">by {it.approved_by}</div>
                      )}
                    </td>
                    <td className="px-3 py-2.5 text-right whitespace-nowrap space-x-1.5">
                      <button
                        onClick={() => openPromoteModal(it)}
                        disabled={!canOpenPromote}
                        className="inline-flex items-center gap-1 px-2 py-1 rounded bg-cyan-950/50 text-cyan-300 hover:bg-cyan-900/60 border border-cyan-500/40 text-[10px] disabled:opacity-40"
                      >
                        <ArrowUpCircle className="w-3 h-3" />
                        Promote
                      </button>
                      <button
                        onClick={() => handleRetire(it.combination_id)}
                        disabled={it.status === "RETIRED"}
                        className="inline-flex items-center gap-1 px-2 py-1 rounded bg-rose-950/40 text-rose-300 hover:bg-rose-900/60 border border-rose-500/30 text-[10px] disabled:opacity-35 disabled:cursor-not-allowed"
                      >
                        <Trash2 className="w-3 h-3" />
                        Retire
                      </button>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {/* Phase 5 Manual Promotion Approval Modal */}
      {promoteTargetItem && (
        <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4">
          <div className="w-full max-w-lg bg-[#0f1623] border border-slate-700 rounded-2xl p-5 space-y-4 font-mono text-xs shadow-2xl">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <div>
                <div className="text-sm font-bold text-white">
                  Manual Stage Promotion · Combination #{promoteTargetItem.combination_id}
                </div>
                <div className="text-[11px] text-slate-400">
                  {promoteTargetItem.strategy_id} ({promoteTargetItem.symbol} {promoteTargetItem.signal_tf}) · Current:{" "}
                  <span className="text-cyan-300">{promoteTargetItem.status}</span>
                </div>
              </div>
              <button
                onClick={() => setPromoteTargetItem(null)}
                className="p-1 text-slate-400 hover:text-white"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {!eligibility ? (
              <div className="py-6 text-center text-slate-400">Loading eligibility &amp; live vs backtest CI audit...</div>
            ) : (
              <div className="space-y-3">
                <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-3 space-y-1.5">
                  <div className="flex justify-between">
                    <span className="text-slate-400">Next Stage:</span>
                    <span className="font-bold text-emerald-300">{eligibility.next_stage || "NONE"}</span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400">Time in Current Stage:</span>
                    <span className="text-slate-200">{eligibility.days_in_stage} days</span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400">Shadow Signals (Resolved):</span>
                    <span className="text-slate-200">
                      {eligibility.shadow?.resolved_signals ?? 0} / {eligibility.shadow?.min_signals_required ?? 30}
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400">DEMO / LIVE Trades:</span>
                    <span className="text-slate-200">
                      {eligibility.live?.demo_trades ?? 0} DEMO · {eligibility.live?.live_trades ?? 0} LIVE
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400">Live E[R] vs OOS 95% CI:</span>
                    <span className="text-slate-200">
                      {Number(eligibility.live?.expectancy_r ?? 0).toFixed(3)}R vs [
                      {Number(eligibility.benchmark?.oos_ci_low ?? 0).toFixed(3)},{" "}
                      {Number(eligibility.benchmark?.oos_ci_high ?? 0).toFixed(3)}]
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400">Live Max DD vs 1.5x MC DD95:</span>
                    <span className="text-slate-200">
                      {Number(eligibility.live?.max_dd_r ?? 0).toFixed(2)}R /{" "}
                      {Number(eligibility.dd_demotion_limit_r ?? 0).toFixed(2)}R
                    </span>
                  </div>
                </div>

                {(eligibility.promotion_blockers || []).length > 0 && (
                  <div className="bg-rose-950/40 border border-rose-500/40 rounded-lg p-3 text-rose-300 space-y-1">
                    <div className="font-bold">Prerequisites Not Met:</div>
                    {eligibility.promotion_blockers.map((b: string, idx: number) => (
                      <div key={idx}>• {b}</div>
                    ))}
                  </div>
                )}

                <div className="space-y-2">
                  <div>
                    <label className="block text-slate-400 mb-1">Operator Identifier (logged with UTC timestamp)</label>
                    <input
                      value={operatorName}
                      onChange={(e) => setOperatorName(e.target.value)}
                      placeholder="Your name"
                      className="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-slate-100"
                    />
                  </div>
                  {eligibility.requires_manual_live_approval && (
                    <div>
                      <label className="block text-amber-300 mb-1">
                        Type exact LIVE approval phrase:{" "}
                        <span className="font-bold text-white">{eligibility.required_confirmation_phrase}</span>
                      </label>
                      <input
                        value={confirmationInput}
                        onChange={(e) => setConfirmationInput(e.target.value)}
                        placeholder={eligibility.required_confirmation_phrase || ""}
                        className="w-full px-3 py-2 rounded-lg bg-slate-950 border border-amber-500/50 text-amber-200"
                      />
                    </div>
                  )}
                  <div>
                    <label className="block text-slate-400 mb-1">Approval Note (optional)</label>
                    <input
                      value={promoteReason}
                      onChange={(e) => setPromoteReason(e.target.value)}
                      placeholder="Verified OOS parity & execution logs"
                      className="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-slate-100"
                    />
                  </div>
                </div>

                <div className="flex justify-end gap-2 pt-2 border-t border-slate-800">
                  <button
                    onClick={() => setPromoteTargetItem(null)}
                    className="px-3 py-1.5 rounded-lg bg-slate-800 text-slate-300 hover:bg-slate-700"
                  >
                    Cancel
                  </button>
                  <button
                    onClick={submitManualPromotion}
                    disabled={submittingPromote || !eligibility.eligible_for_proposal || !operatorName.trim()}
                    className="px-4 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-slate-950 font-bold disabled:opacity-40"
                  >
                    {submittingPromote ? "Promoting..." : `Approve -> ${eligibility.next_stage || ""}`}
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {runs.length > 0 && (
        <div className="bg-[#121824] border border-slate-800 rounded-xl p-3 space-y-2">
          <div className="text-xs font-bold text-slate-300 font-mono">
            Recent Factory Runs (Cumulative Trials &amp; Holdout Access Audit)
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2 text-[11px] font-mono">
            {runs.slice(0, 6).map((r) => (
              <div key={r.id} className="bg-slate-950/70 border border-slate-800 rounded-lg p-2.5">
                <div className="flex justify-between text-slate-200">
                  <span>
                    Run #{r.id} · {r.strategy_family} ({r.symbol} {r.timeframe})
                  </span>
                  <span className="text-cyan-400">{r.status}</span>
                </div>
                <div className="text-slate-400 mt-1">
                  Trials: {r.n_trials} (Cumulative: {r.total_trials_cumulative}) · Holdout Unlocks:{" "}
                  {(r.holdout_access_log || []).length}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
};
