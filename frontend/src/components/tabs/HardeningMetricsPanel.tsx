import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Database,
  HardDrive,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";
import { api } from "../../services/api";
import { useToast } from "../Toast";

interface HardeningMetricsPanelProps {
  accountType?: string;
}

const fmtBytes = (bytes: number): string => {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
};

export const HardeningMetricsPanel: React.FC<HardeningMetricsPanelProps> = ({
  accountType,
}) => {
  const toast = useToast();
  const [windowHours, setWindowHours] = useState<number>(24);
  const [metrics, setMetrics] = useState<any>(null);
  const [backups, setBackups] = useState<any[]>([]);
  const [divergence, setDivergence] = useState<any>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [checkingDiv, setCheckingDiv] = useState<boolean>(false);
  const [runningBackup, setRunningBackup] = useState<boolean>(false);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [m, b] = await Promise.all([
        api.system.getMetrics(windowHours, accountType),
        api.system.listBackups().catch(() => ({ backups: [] })),
      ]);
      setMetrics(m);
      setBackups(Array.isArray(b?.backups) ? b.backups : []);
    } catch (err: any) {
      console.warn("Hardening metrics load error:", err);
    } finally {
      setLoading(false);
    }
  }, [windowHours, accountType]);

  useEffect(() => {
    loadAll();
    const id = setInterval(loadAll, 30000);
    return () => clearInterval(id);
  }, [loadAll]);

  const handleCheckDivergence = async () => {
    setCheckingDiv(true);
    try {
      const res = await api.system.checkDivergence({
        account_type: accountType,
        send_alert: true,
      });
      setDivergence(res);
      if (res?.divergence_detected) {
        toast.error(
          "Divergence Detected",
          `${res.divergence_count} ledger/broker mismatch(es) found (${res.severity}).`
        );
      } else if (res?.mt5_online === false) {
        toast.info("MT5 Offline", res.note || "Live broker comparison skipped.");
      } else {
        toast.success("Ledger & Broker Synced", "Zero ledger/broker divergences detected.");
      }
      await loadAll();
    } catch (err: any) {
      toast.error("Divergence Check Failed", err?.message || "Unexpected error");
    } finally {
      setCheckingDiv(false);
    }
  };

  const handleRunBackup = async () => {
    setRunningBackup(true);
    try {
      const res = await api.system.runBackup({ retention_count: 14, label: "manual" });
      toast.success(
        "Backup Created",
        `${res.backup_name}: ${res.tables_backed_up} tables (${res.total_rows} rows) + ${res.parquet_files_count} Parquet files (${fmtBytes(res.size_bytes)}).`
      );
      await loadAll();
    } catch (err: any) {
      toast.error("Backup Failed", err?.message || "Unexpected error");
    } finally {
      setRunningBackup(false);
    }
  };

  const gateEntries: Array<[string, number]> = metrics?.gate_hits
    ? Object.entries(metrics.gate_hits).map(([k, v]) => [k, Number(v || 0)])
    : [];
  const maxGateCount = gateEntries.reduce((mx, [, v]) => Math.max(mx, v), 1);

  const divSeverity = String(divergence?.severity || "UNKNOWN").toUpperCase();
  const divBadgeCls =
    divSeverity === "OK"
      ? "bg-emerald-950/70 text-emerald-300 border-emerald-700/60"
      : divSeverity === "WARNING"
      ? "bg-amber-950/70 text-amber-300 border-amber-700/60"
      : divSeverity === "CRITICAL"
      ? "bg-rose-950/70 text-rose-300 border-rose-700/60"
      : "bg-slate-900 text-slate-400 border-slate-700";

  return (
    <div className="bg-slate-950/80 border border-slate-800/80 rounded-2xl p-4 sm:p-5 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Activity className="w-4 h-4 text-cyan-400" />
          <h3 className="text-sm font-bold text-slate-100 tracking-wide">
            Operational Hardening &amp; Telemetry
          </h3>
          <span className="text-[10px] px-2 py-0.5 rounded-full bg-slate-900 border border-slate-700 text-slate-400 font-mono">
            PHASE 7
          </span>
        </div>

        <div className="flex items-center gap-2">
          <select
            value={windowHours}
            onChange={(e) => setWindowHours(Number(e.target.value) || 24)}
            className="bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 text-xs text-slate-200 focus:outline-none focus:border-cyan-500"
          >
            <option value={24}>Last 24h</option>
            <option value={72}>Last 72h</option>
            <option value={168}>Last 7d</option>
          </select>
          <button
            onClick={loadAll}
            disabled={loading}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-700 text-xs text-slate-200 transition disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
        </div>
      </div>

      {/* KPI Strip: Orders, Rejects, Stuck Submissions, LLM Cost */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <div className="bg-slate-900/70 border border-slate-800 rounded-xl p-3">
          <div className="text-[10px] uppercase tracking-wider text-slate-400">
            Orders ({windowHours}h)
          </div>
          <div className="text-xl font-bold text-white mt-0.5 tabular-nums">
            {metrics?.orders?.total ?? 0}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">
            Open: <span className="text-cyan-300 font-semibold">{metrics?.orders?.open ?? 0}</span>{" "}
            · Closed: <span className="text-emerald-300 font-semibold">{metrics?.orders?.closed ?? 0}</span>
          </div>
        </div>

        <div className="bg-slate-900/70 border border-slate-800 rounded-xl p-3">
          <div className="text-[10px] uppercase tracking-wider text-slate-400">
            Rejects &amp; Gate Blocks
          </div>
          <div className="text-xl font-bold text-amber-300 mt-0.5 tabular-nums">
            {metrics?.rejects_total ?? 0}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">
            Failed: <span className="text-rose-300 font-semibold">{metrics?.orders?.failed ?? 0}</span>{" "}
            · Stuck: <span className="text-amber-300 font-semibold">{metrics?.orders?.submitting_stuck ?? 0}</span>
          </div>
        </div>

        <div className="bg-slate-900/70 border border-slate-800 rounded-xl p-3">
          <div className="text-[10px] uppercase tracking-wider text-slate-400">
            Alerts ({windowHours}h)
          </div>
          <div className="text-xl font-bold text-slate-100 mt-0.5 tabular-nums">
            {(metrics?.alerts?.by_severity?.CRITICAL ?? 0) +
              (metrics?.alerts?.by_severity?.ERROR ?? 0) +
              (metrics?.alerts?.by_severity?.WARNING ?? 0)}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">
            Crit: <span className="text-rose-400 font-semibold">{metrics?.alerts?.by_severity?.CRITICAL ?? 0}</span>{" "}
            · Warn: <span className="text-amber-300 font-semibold">{metrics?.alerts?.by_severity?.WARNING ?? 0}</span>
          </div>
        </div>

        <div className="bg-slate-900/70 border border-slate-800 rounded-xl p-3">
          <div className="text-[10px] uppercase tracking-wider text-slate-400">
            LLM Spend Today
          </div>
          <div className="text-xl font-bold text-cyan-300 mt-0.5 tabular-nums">
            ${Number(metrics?.llm_usage_today?.estimated_cost_usd ?? 0).toFixed(4)}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">
            {metrics?.llm_usage_today?.calls ?? 0} calls ·{" "}
            {(metrics?.llm_usage_today?.total_tokens ?? 0).toLocaleString()} tok
          </div>
        </div>
      </div>

      {/* Gate Hits & Ledger-vs-Broker Divergence */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* Gate Hits Breakdown */}
        <div className="bg-slate-900/50 border border-slate-800 rounded-xl p-3.5 space-y-2.5">
          <div className="flex items-center justify-between">
            <span className="text-xs font-semibold text-slate-200 flex items-center gap-1.5">
              <ShieldAlert className="w-3.5 h-3.5 text-amber-400" />
              Deterministic Gate Hits ({windowHours}h)
            </span>
            <span className="text-[10px] text-slate-500">
              {gateEntries.length} active gate bucket(s)
            </span>
          </div>
          {gateEntries.length === 0 ? (
            <div className="text-xs text-slate-500 py-4 text-center">
              Zero gate rejections recorded in the selected window.
            </div>
          ) : (
            <div className="space-y-2">
              {gateEntries.map(([gate, count]) => (
                <div key={gate} className="space-y-1">
                  <div className="flex items-center justify-between text-[11px]">
                    <span className="font-mono text-slate-300">{gate}</span>
                    <span className="font-bold text-amber-300 tabular-nums">{count}</span>
                  </div>
                  <div className="w-full h-1.5 bg-slate-800 rounded-full overflow-hidden">
                    <div
                      className="h-full bg-amber-500/80 rounded-full"
                      style={{ width: `${Math.max(6, Math.round((count / maxGateCount) * 100))}%` }}
                    />
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Ledger vs Broker Divergence Monitor */}
        <div className="bg-slate-900/50 border border-slate-800 rounded-xl p-3.5 space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-semibold text-slate-200 flex items-center gap-1.5">
              <ShieldCheck className="w-3.5 h-3.5 text-cyan-400" />
              Ledger vs Broker Divergence
            </span>
            <button
              onClick={handleCheckDivergence}
              disabled={checkingDiv}
              className="px-2.5 py-1 rounded-lg bg-cyan-950/70 hover:bg-cyan-900/70 border border-cyan-700/60 text-[11px] font-semibold text-cyan-200 transition disabled:opacity-50"
            >
              {checkingDiv ? "Checking..." : "Check Divergence Now"}
            </button>
          </div>

          {divergence ? (
            <div className="space-y-2 text-xs">
              <div className="flex flex-wrap items-center gap-2">
                <span className={`px-2 py-0.5 rounded border text-[10px] font-bold ${divBadgeCls}`}>
                  {divSeverity}
                </span>
                <span className="text-slate-300">
                  Ledger Open: <b>{divergence.ledger_open_count}</b> · Broker Open:{" "}
                  <b>{divergence.broker_open_count}</b>
                </span>
                <span className="text-[10px] text-slate-500 ml-auto">
                  {divergence.checked_at_ist || divergence.checked_at_utc}
                </span>
              </div>
              {divergence.note && (
                <div className="text-[11px] text-slate-400">{divergence.note}</div>
              )}
              {divergence.divergence_detected && (
                <div className="p-2.5 rounded-lg bg-rose-950/40 border border-rose-800/60 space-y-1 text-[11px] text-rose-200">
                  <div>
                    Broker-only: <b>{divergence.broker_only?.length ?? 0}</b> · Ledger-only:{" "}
                    <b>{divergence.ledger_only?.length ?? 0}</b> · SL mismatches:{" "}
                    <b>{divergence.sl_mismatches?.length ?? 0}</b> · Volume mismatches:{" "}
                    <b>{divergence.volume_mismatches?.length ?? 0}</b>
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div className="text-xs text-slate-400 space-y-1">
              <div>
                Compares MySQL <code className="text-cyan-300">trade_ledger</code> OPEN rows against
                live MT5 positions (naked SL, phantom rows, lot mismatches).
              </div>
              {metrics?.alerts?.last_divergence_event && (
                <div className="flex items-center gap-1.5 text-[11px] text-amber-300 pt-1">
                  <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                  <span>
                    Last recorded: {metrics.alerts.last_divergence_event.title} (
                    {metrics.alerts.last_divergence_event.severity})
                  </span>
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Verified MySQL + Parquet Backups */}
      <div className="bg-slate-900/50 border border-slate-800 rounded-xl p-3.5 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-200">
            <HardDrive className="w-3.5 h-3.5 text-emerald-400" />
            SHA-256 Verified MySQL + Parquet Backups
            <span className="text-[10px] text-slate-500 font-normal">
              ({backups.length} stored)
            </span>
          </div>
          <button
            onClick={handleRunBackup}
            disabled={runningBackup}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-emerald-950/70 hover:bg-emerald-900/70 border border-emerald-700/60 text-[11px] font-semibold text-emerald-200 transition disabled:opacity-50"
          >
            <Database className="w-3.5 h-3.5" />
            {runningBackup ? "Backing Up..." : "Run Backup Now"}
          </button>
        </div>

        {backups.length === 0 ? (
          <div className="text-xs text-slate-500 py-2">
            No backups recorded yet. Click &quot;Run Backup Now&quot; or configure the Windows VPS nightly task.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-[11px]">
              <thead>
                <tr className="text-slate-400 border-b border-slate-800">
                  <th className="py-1.5 pr-3">Bundle</th>
                  <th className="py-1.5 px-2">DB</th>
                  <th className="py-1.5 px-2">Tables / Rows</th>
                  <th className="py-1.5 px-2">Parquet</th>
                  <th className="py-1.5 pl-2 text-right">Size</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60">
                {backups.slice(0, 5).map((b: any) => (
                  <tr key={b.backup_name} className="text-slate-200">
                    <td className="py-1.5 pr-3 font-mono text-cyan-300 flex items-center gap-1">
                      <CheckCircle2 className="w-3 h-3 text-emerald-400 shrink-0" />
                      {b.backup_name}
                    </td>
                    <td className="py-1.5 px-2 text-slate-400">{b.database_name}</td>
                    <td className="py-1.5 px-2 tabular-nums">
                      {b.tables_backed_up} / {Number(b.total_rows || 0).toLocaleString()}
                    </td>
                    <td className="py-1.5 px-2 tabular-nums">{b.parquet_files_count ?? 0} files</td>
                    <td className="py-1.5 pl-2 text-right tabular-nums text-slate-300">
                      {fmtBytes(Number(b.size_bytes || 0))}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
};
