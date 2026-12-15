import React, { useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Download,
  Lock,
  Play,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  X,
} from "lucide-react";
import { api } from "../../services/api";
import { safeArr } from "../../utils/format";
import { useToast } from "../Toast";

export const LearningEnginePanel: React.FC = () => {
  const toast = useToast();
  const [loading, setLoading] = useState(false);
  const [runningJob, setRunningJob] = useState(false);
  const [overview, setOverview] = useState<any | null>(null);
  const [scorecards, setScorecards] = useState<any[]>([]);
  const [rules, setRules] = useState<any[]>([]);
  const [contradictions, setContradictions] = useState<any[]>([]);
  const [blockedData, setBlockedData] = useState<{ rule_summaries: any[]; blocked_setups: any[] }>({
    rule_summaries: [],
    blocked_setups: [],
  });
  const [runs, setRuns] = useState<any[]>([]);
  const [explainData, setExplainData] = useState<any | null>(null);
  const [explainInput, setExplainInput] = useState("");

  const fetchAll = async () => {
    setLoading(true);
    try {
      const [ov, sc, rl, bl, rn] = await Promise.all([
        api.learning.getOverview().catch(() => null),
        api.learning.getScorecards(15).catch(() => ({ scorecards: [] })),
        api.learning.getRules().catch(() => ({ rules: [], contradictions: [] })),
        api.learning.getBlockedOutcomes(50).catch(() => ({ rule_summaries: [], blocked_setups: [] })),
        api.learning.getRuns(20).catch(() => []),
      ]);
      setOverview(ov);
      setScorecards(safeArr<any>(sc?.scorecards));
      setRules(safeArr<any>(rl?.rules));
      setContradictions(safeArr<any>(rl?.contradictions));
      setBlockedData({
        rule_summaries: safeArr<any>(bl?.rule_summaries),
        blocked_setups: safeArr<any>(bl?.blocked_setups),
      });
      setRuns(safeArr<any>(rn));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchAll();
  }, []);

  const handleRunNow = async () => {
    setRunningJob(true);
    try {
      const res = await api.learning.runNow({ seed: 42 });
      toast.success(
        `Learning run #${res.run_id} completed (${res.hypotheses_tested} hypotheses, ${res.counterfactuals_resolved} counterfactuals).`
      );
      await fetchAll();
    } catch (e: any) {
      toast.error(e?.message || "Learning run failed");
    } finally {
      setRunningJob(false);
    }
  };

  const handleRuleStatus = async (ruleId: number, nextStatus: string) => {
    try {
      await api.learning.updateRuleStatus(ruleId, nextStatus);
      toast.success(`Rule #${ruleId} set to ${nextStatus}`);
      await fetchAll();
    } catch (e: any) {
      toast.error(e?.message || "Failed to update rule status");
    }
  };

  const handleExplain = async (itemId: number, kind: "auto" | "feature" | "trade" = "auto") => {
    try {
      const data = await api.learning.explain(itemId, kind);
      setExplainData(data);
    } catch (e: any) {
      toast.error(e?.message || `No explanation found for #${itemId}`);
    }
  };

  const handleExportCsv = async () => {
    try {
      await api.learning.exportFeaturesCsv();
      toast.success("Downloaded trade_features CSV.");
    } catch (e: any) {
      toast.error(e?.message || "CSV export failed");
    }
  };

  const edge = overview?.edge_summary;
  const gate = overview?.live_edge_gate;
  const fs = overview?.feature_store;

  return (
    <div className="space-y-4">
      {/* Honest Edge Overview Banner & Quick Actions */}
      <div
        className={`rounded-xl border p-4 ${
          edge?.has_proven_edge
            ? "bg-emerald-950/30 border-emerald-700/60"
            : "bg-amber-950/30 border-amber-700/60"
        }`}
      >
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
          <div className="space-y-1">
            <div className="flex items-center gap-2">
              {edge?.has_proven_edge ? (
                <ShieldCheck className="w-5 h-5 text-emerald-400 shrink-0" />
              ) : (
                <ShieldAlert className="w-5 h-5 text-amber-400 shrink-0" />
              )}
              <h3 className="text-sm font-bold text-white">
                {edge?.has_proven_edge
                  ? "Measured Positive Rolling Edge (95% CI > 0)"
                  : "No Proven Edge Yet — PAPER Trading Recommended"}
              </h3>
            </div>
            <p className="text-xs text-slate-300">
              {edge?.banner || "Run backtests or paper trades to accumulate resolved trades before judging edge."}
            </p>
            <p className="text-[11px] font-mono text-slate-400">
              Live Edge Gate: {gate?.enabled ? (gate?.live_auto_allowed ? "OPEN" : "BLOCKING LIVE AUTO") : "DISABLED"}
              {gate?.override_active ? " (Operator Override Active)" : ""}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              onClick={handleRunNow}
              disabled={runningJob}
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-bold bg-indigo-600 hover:bg-indigo-500 text-white disabled:opacity-50"
            >
              <Play className="w-3.5 h-3.5" />
              {runningJob ? "Running..." : "Run Learning Now"}
            </button>
            <button
              onClick={handleExportCsv}
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-bold bg-slate-800 hover:bg-slate-700 text-slate-200"
            >
              <Download className="w-3.5 h-3.5" />
              CSV Export
            </button>
            <button
              onClick={fetchAll}
              disabled={loading}
              className="p-2 rounded-lg bg-slate-900 border border-slate-700 text-slate-300 hover:text-white"
              title="Refresh learning telemetry"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            </button>
          </div>
        </div>

        {/* KPI Grid */}
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 mt-3 pt-3 border-t border-slate-800/80 text-xs">
          <div className="bg-[#0b0f17] rounded-lg p-2.5 border border-slate-800">
            <div className="text-[10px] uppercase text-slate-400">Expectancy (95% CI)</div>
            <div className="font-mono font-bold text-white mt-0.5">
              {edge ? `${Number(edge.expectancy_r).toFixed(3)}R` : "0.000R"}
            </div>
            <div className="text-[10px] font-mono text-slate-400">
              [{edge ? Number(edge.ci_low).toFixed(3) : "0.000"}, {edge ? Number(edge.ci_high).toFixed(3) : "0.000"}]
            </div>
          </div>
          <div className="bg-[#0b0f17] rounded-lg p-2.5 border border-slate-800">
            <div className="text-[10px] uppercase text-slate-400">Resolved Trades</div>
            <div className="font-mono font-bold text-white mt-0.5">{edge?.trades ?? 0}</div>
            <div className="text-[10px] text-slate-400">Win Rate: {edge?.win_rate_pct ?? 0}%</div>
          </div>
          <div className="bg-[#0b0f17] rounded-lg p-2.5 border border-slate-800">
            <div className="text-[10px] uppercase text-slate-400">Feature Store</div>
            <div className="font-mono font-bold text-white mt-0.5">{fs?.total ?? 0} rows</div>
            <div className="text-[10px] text-slate-400">
              {fs?.taken ?? 0} taken · {fs?.blocked ?? 0} blocked
            </div>
          </div>
          <div className="bg-[#0b0f17] rounded-lg p-2.5 border border-slate-800">
            <div className="text-[10px] uppercase text-slate-400">Counterfactuals</div>
            <div className="font-mono font-bold text-white mt-0.5">{fs?.counterfactuals_resolved ?? 0} resolved</div>
            <div className="text-[10px] text-slate-400">
              Active Lessons: {overview?.active_lessons_count ?? 0}
            </div>
          </div>
        </div>
      </div>

      {/* Contradiction Alerts */}
      {contradictions.length > 0 && (
        <div className="bg-rose-950/40 border border-rose-700 rounded-xl p-3 text-xs text-rose-200 space-y-1">
          <div className="flex items-center gap-1.5 font-bold text-rose-300">
            <AlertTriangle className="w-4 h-4" />
            Contradictory LIVE Rules Detected ({contradictions.length})
          </div>
          {contradictions.map((c, idx) => (
            <div key={idx} className="font-mono text-[11px]">
              {c.reason}
            </div>
          ))}
        </div>
      )}

      {/* Strategy / Pair Scorecards */}
      <div className="bg-[#121824] border border-slate-800 rounded-xl p-3 space-y-2">
        <div className="flex items-center justify-between">
          <h4 className="text-xs font-bold uppercase tracking-wider text-slate-200 flex items-center gap-1.5">
            <Activity className="w-4 h-4 text-sky-400" />
            Strategy / Pair Scorecards (Bounded Adaptive Risk 0.25x–1.00x)
          </h4>
          <span className="text-[11px] font-mono text-slate-400">{scorecards.length} cell(s)</span>
        </div>
        {scorecards.length === 0 ? (
          <p className="text-xs text-slate-400 py-2">
            No resolved scorecard cells yet. Record taken trades in PAPER/DEMO or backtest to populate scorecards.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs font-mono">
              <thead className="text-[10px] uppercase text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="py-1.5 pr-2">Pair / Mode</th>
                  <th className="py-1.5 pr-2">Session / Dir</th>
                  <th className="py-1.5 pr-2">N</th>
                  <th className="py-1.5 pr-2">Expectancy (95% CI)</th>
                  <th className="py-1.5 pr-2">Risk Mult</th>
                  <th className="py-1.5">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70">
                {scorecards.slice(0, 20).map((c, idx) => (
                  <tr key={idx} className="text-slate-200">
                    <td className="py-1.5 pr-2 font-bold">
                      {c.symbol} <span className="text-slate-400">{c.mode}</span>
                    </td>
                    <td className="py-1.5 pr-2">
                      {c.session} · {c.direction}
                    </td>
                    <td className="py-1.5 pr-2">{c.trades}</td>
                    <td className="py-1.5 pr-2">
                      {Number(c.expectancy_r).toFixed(3)}R [{Number(c.ci_low).toFixed(2)}, {Number(c.ci_high).toFixed(2)}]
                    </td>
                    <td className="py-1.5 pr-2">{Number(c.risk_multiplier).toFixed(2)}x</td>
                    <td className="py-1.5">
                      <span
                        className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${
                          c.paused
                            ? "bg-rose-900/60 text-rose-300"
                            : c.cell_status === "PROVEN_POSITIVE"
                            ? "bg-emerald-900/60 text-emerald-300"
                            : "bg-slate-800 text-slate-300"
                        }`}
                      >
                        {c.cell_status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Rule Lifecycle Board */}
      <div className="bg-[#121824] border border-slate-800 rounded-xl p-3 space-y-2">
        <div className="flex items-center justify-between">
          <h4 className="text-xs font-bold uppercase tracking-wider text-slate-200">
            Rule Lifecycle Board (CANDIDATE → SHADOW → LIVE → DEPRECATED)
          </h4>
          <span className="text-[11px] font-mono text-slate-400">{rules.length} rule(s)</span>
        </div>
        {rules.length === 0 ? (
          <p className="text-xs text-slate-400 py-2">No learned rules created yet.</p>
        ) : (
          <div className="space-y-2">
            {rules.slice(0, 20).map((r) => (
              <div
                key={r.id}
                className="bg-[#0b0f17] border border-slate-800 rounded-lg p-2.5 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 text-xs"
              >
                <div className="space-y-0.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-mono font-bold text-white">{r.rule_code}</span>
                    <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-slate-800 text-sky-300">
                      {r.symbol} {r.mode}
                    </span>
                    <span
                      className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${
                        r.status === "LIVE"
                          ? "bg-emerald-900/60 text-emerald-300"
                          : r.status === "SHADOW"
                          ? "bg-indigo-900/60 text-indigo-300"
                          : r.status === "LOCKED"
                          ? "bg-amber-900/60 text-amber-300"
                          : "bg-slate-800 text-slate-400"
                      }`}
                    >
                      {r.status}
                    </span>
                    {r.contradicts_rule_code && (
                      <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-rose-900/60 text-rose-300">
                        Contradicts {r.contradicts_rule_code}
                      </span>
                    )}
                  </div>
                  <div className="font-mono text-[11px] text-slate-300 break-all">
                    {JSON.stringify(r.condition)}
                  </div>
                  <div className="text-[11px] text-slate-400 font-mono">
                    Shadow n={r.shadow_occurrences} · Benefit {Number(r.shadow_benefit_r).toFixed(2)}R
                    {r.fdr_q_value != null ? ` · FDR q=${Number(r.fdr_q_value).toFixed(4)}` : ""}
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-1 shrink-0">
                  <button
                    onClick={() => handleRuleStatus(r.id, "SHADOW")}
                    className="px-2 py-1 rounded bg-indigo-900/50 hover:bg-indigo-800 text-indigo-200 text-[10px] font-bold"
                  >
                    Shadow
                  </button>
                  <button
                    onClick={() => handleRuleStatus(r.id, "LIVE")}
                    className="px-2 py-1 rounded bg-emerald-900/50 hover:bg-emerald-800 text-emerald-200 text-[10px] font-bold"
                  >
                    Approve Live
                  </button>
                  <button
                    onClick={() => handleRuleStatus(r.id, "LOCKED")}
                    className="px-2 py-1 rounded bg-amber-900/50 hover:bg-amber-800 text-amber-200 text-[10px] font-bold flex items-center gap-0.5"
                  >
                    <Lock className="w-3 h-3" /> Lock
                  </button>
                  <button
                    onClick={() => handleRuleStatus(r.id, "DEPRECATED")}
                    className="px-2 py-1 rounded bg-rose-900/50 hover:bg-rose-800 text-rose-200 text-[10px] font-bold"
                  >
                    Deprecate
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Blocked-Setup Counterfactual Outcomes + Drill-Down */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="bg-[#121824] border border-slate-800 rounded-xl p-3 space-y-2">
          <h4 className="text-xs font-bold uppercase tracking-wider text-slate-200">
            Blocked-Setup Counterfactual Impact
          </h4>
          {blockedData.rule_summaries.length === 0 ? (
            <p className="text-xs text-slate-400">No blocked setups recorded yet.</p>
          ) : (
            <div className="space-y-1.5">
              {blockedData.rule_summaries.map((s, idx) => (
                <div key={idx} className="bg-[#0b0f17] border border-slate-800 rounded-lg p-2 text-xs font-mono text-slate-200">
                  {s.summary_text}
                </div>
              ))}
            </div>
          )}
          {blockedData.blocked_setups.length > 0 && (
            <div className="space-y-1 pt-2 border-t border-slate-800">
              <div className="text-[10px] uppercase text-slate-400">Recent Blocked Setups (tap to inspect)</div>
              {blockedData.blocked_setups.slice(0, 8).map((b) => (
                <button
                  key={b.feature_id}
                  onClick={() => handleExplain(b.feature_id, "feature")}
                  className="w-full text-left bg-[#0b0f17] hover:bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-[11px] font-mono flex items-center justify-between gap-2"
                >
                  <span>
                    #{b.feature_id} {b.symbol} {b.direction} · {b.blocked_by_rule_code || b.blocked_by_gate}
                  </span>
                  <span className="text-slate-400">
                    {b.would_have_r != null ? `would_have=${Number(b.would_have_r).toFixed(2)}R` : "pending"}
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>

        {/* Learning Run Log + Why Taken/Blocked Lookup */}
        <div className="bg-[#121824] border border-slate-800 rounded-xl p-3 space-y-3">
          <div className="space-y-1.5">
            <h4 className="text-xs font-bold uppercase tracking-wider text-slate-200">
              Why Was This Trade Taken / Blocked?
            </h4>
            <div className="flex gap-2">
              <input
                type="number"
                value={explainInput}
                onChange={(e) => setExplainInput(e.target.value)}
                placeholder="Trade ID or Feature ID..."
                className="flex-1 bg-[#0b0f17] border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-white"
              />
              <button
                onClick={() => {
                  const idNum = Number(explainInput);
                  if (idNum > 0) handleExplain(idNum, "auto");
                }}
                className="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-xs font-bold text-white flex items-center gap-1"
              >
                <Search className="w-3.5 h-3.5" /> Inspect
              </button>
            </div>
            {explainData && (
              <div className="bg-[#0b0f17] border border-sky-800/70 rounded-lg p-2.5 text-[11px] font-mono space-y-1">
                <div className="flex items-center justify-between">
                  <span className="font-bold text-sky-300">
                    {explainData.symbol} {explainData.mode} {explainData.direction} ({explainData.status})
                  </span>
                  <button onClick={() => setExplainData(null)} className="text-slate-400 hover:text-white">
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
                {explainData.blocked_by_gate && (
                  <div className="text-rose-300">
                    Blocked by: {explainData.blocked_by_gate}
                    {explainData.blocked_by_rule_code ? ` (${explainData.blocked_by_rule_code})` : ""}
                  </div>
                )}
                {explainData.arbiter_decision && (
                  <div className="text-slate-300">
                    Arbiter: {explainData.arbiter_decision.decision} — {explainData.arbiter_decision.reason}
                  </div>
                )}
                {explainData.gate_result && (
                  <div className="text-slate-300">
                    GateChain: allowed={String(explainData.gate_result.allowed)}
                    {explainData.gate_result.primary_reason ? ` (${explainData.gate_result.primary_reason})` : ""}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="space-y-1.5 pt-2 border-t border-slate-800">
            <h4 className="text-xs font-bold uppercase tracking-wider text-slate-200">
              Learning Run Log ({runs.length})
            </h4>
            {runs.length === 0 ? (
              <p className="text-xs text-slate-400">No learning runs recorded yet.</p>
            ) : (
              <div className="space-y-1 max-h-56 overflow-y-auto">
                {runs.map((rn) => (
                  <div
                    key={rn.id}
                    className="bg-[#0b0f17] border border-slate-800 rounded-lg p-2 text-[11px] font-mono flex flex-wrap justify-between gap-1"
                  >
                    <span className="text-white font-bold">
                      Run #{rn.id} ({rn.status}) · seed={rn.seed}
                    </span>
                    <span className="text-slate-400">{rn.started_at_ist}</span>
                    <div className="w-full text-slate-400">
                      Hyps: {rn.hypotheses_tested} · CF: {rn.counterfactuals_resolved} · Shadow+:{" "}
                      {safeArr(rn.promoted_to_shadow).length} · Live+: {safeArr(rn.promoted_to_live).length} · Demoted:{" "}
                      {safeArr(rn.demoted).length}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
